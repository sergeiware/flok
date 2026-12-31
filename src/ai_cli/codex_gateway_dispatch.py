"""Route a bound thread's gateway requests through its policy admission gate.

Wired into session launch through :mod:`ai_cli.codex_policy_gateway` and
:mod:`ai_cli.codex_publisher`. Enforces fail-closed method allowlists separating
the kernel-proved owner TUI from same-user observers while routing turns and
settings updates through :class:`ai_cli.codex_gateway_policy.GatewayPolicy`.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from . import output as _out
from .codex_engine_rpc import EngineRpc
from .codex_gateway_ingress import GatewaySocket
from .codex_gateway_policy import GatewayPolicy
from .codex_policy_fence import PolicyFenceError
from .output import Tag

_OBSERVER_THREAD_READS = frozenset({"thread/read", "thread/items/list", "thread/queue/list"})
_OWNER_THREAD_METHODS = _OBSERVER_THREAD_READS | frozenset(
    {
        "mcpServer/resource/read",
        "thread/turns/list",
        "thread/name/set",
        "thread/queue/add",
        "thread/queue/update",
        "thread/queue/delete",
        "thread/queue/reorder",
        "thread/readState/update",
        "thread/compact/start",
        "review/start",
        "thread/shellCommand",
        "thread/goal/set",
        "thread/goal/get",
        "thread/goal/clear",
        "thread/unsubscribe",
        "thread/backgroundTerminals/clean",
        "thread/revert",
        "thread/metadata/update",
        "thread/attachment/add",
        "thread/attachment/list",
        "thread/attachment/remove",
        "thread/attachmentOwner/list",
        "thread/approveGuardianDeniedAction",
        "turn/interrupt",
        "turn/steer",
    }
)
_OWNER_READS = frozenset(
    {
        "thread/loaded/list",
        "thread/list",
        "model/list",
        "modelProvider/list",
        "modelProvider/capabilities/read",
        "account/read",
        "account/rateLimits/read",
        "account/usage/read",
        "account/securitySetup/read",
        "account/workspaceMessages/read",
        "account/bedrock/checkGovCloudRequirements",
        "hooks/list",
        "skills/list",
        "app/list",
        "app/installed",
        "app/read",
        "plugin/list",
        "plugin/installed",
        "plugin/read",
        "plugin/skill/read",
        "mcpServerStatus/list",
        "collaborationMode/list",
        "experimentalFeature/list",
        "permissionProfile/list",
        "config/read",
        "configRequirements/read",
        "fuzzyFileSearch",
        "threadSection/list",
    }
)
_OWNER_MUTATION_FIELDS = {
    "thread/name/set": frozenset({"threadId", "name"}),
    "thread/queue/add": frozenset({"threadId", "clientUserMessageId", "input", "responsesapiClientMetadata"}),
    "thread/queue/update": frozenset({"threadId", "queuedSubmissionId", "input", "responsesapiClientMetadata"}),
    "thread/queue/delete": frozenset({"threadId", "queuedSubmissionId"}),
    "thread/queue/reorder": frozenset({"threadId", "queuedSubmissionIds"}),
    "thread/readState/update": frozenset({"threadId", "expectedRevision", "operation"}),
    "thread/compact/start": frozenset({"threadId"}),
    "review/start": frozenset({"threadId", "target", "delivery"}),
    "thread/shellCommand": frozenset({"threadId", "command", "timeoutMs"}),
    "thread/goal/set": frozenset({"threadId", "objective", "origin", "status", "tokenBudget"}),
    "thread/goal/get": frozenset({"threadId"}),
    "thread/goal/clear": frozenset({"threadId", "origin"}),
    "thread/unsubscribe": frozenset({"threadId"}),
    "mcpServer/resource/read": frozenset(
        {"threadId", "server", "uri", "environmentId", "connectorId", "originCallId", "target", "_meta"}
    ),
    "thread/backgroundTerminals/clean": frozenset({"threadId"}),
    "thread/revert": frozenset({"threadId", "beforeTurnId"}),
    "thread/metadata/update": frozenset({"threadId", "gitInfo"}),
    "turn/interrupt": frozenset({"threadId", "turnId"}),
    "turn/steer": frozenset(
        {
            "threadId",
            "expectedTurnId",
            "input",
            "additionalContext",
            "clientUserMessageId",
            "responsesapiClientMetadata",
            "responsesapiClientMetadataPatch",
        }
    ),
}


class BoundGatewayDispatcher:
    """A single bound thread with separate owner and publisher connections."""

    def __init__(self, engine: EngineRpc, policy: GatewayPolicy, thread_id: str, initialize_result: dict[str, Any]):
        self._engine = engine
        self._policy = policy
        self._thread_id = thread_id
        self._initialize_result = deepcopy(initialize_result)
        self._clients: dict[GatewaySocket, bool] = {}
        self._owner: GatewaySocket | None = None
        self._server_requests: set[int | str] = set()
        self._outbound: set[asyncio.Task[None]] = set()
        self._admission = asyncio.Lock()

    async def _reply(self, connection: GatewaySocket, request_id: int | str, reply: dict[str, Any]) -> None:
        response = dict(reply)
        response["id"] = request_id
        await connection.write_message(response)

    async def _deny(
        self, connection: GatewaySocket, request_id: int | str, message: str = "gateway request denied"
    ) -> None:
        await self._reply(connection, request_id, {"error": {"code": -32001, "message": message}})

    def disconnect(self, connection: GatewaySocket) -> None:
        self._clients.pop(connection, None)
        if connection is self._owner:
            self._owner = None
            self._server_requests.clear()
            self._policy.invalidate()

    def on_engine_message(self, message: dict[str, Any]) -> None:
        """Deliver server requests only to the connected owner; broadcast notifications."""
        request_id = message.get("id")
        if "method" not in message:
            self._policy.invalidate()
            return
        if request_id is not None:
            if type(request_id) not in (str, int) or self._owner is None or request_id in self._server_requests:
                self._policy.invalidate()
                return
            self._server_requests.add(request_id)
            targets = (self._owner,)
        else:
            targets = tuple(self._clients)

        async def send(connection: GatewaySocket) -> None:
            try:
                await connection.write_message(message)
            except Exception:
                connection.close()

        for connection in targets:
            task = asyncio.create_task(send(connection))
            self._outbound.add(task)
            task.add_done_callback(self._outbound.discard)

    async def __call__(self, owner: bool, message: dict[str, Any], connection: GatewaySocket) -> None:
        method = message.get("method")
        request_id = message.get("id")
        if request_id is not None and type(request_id) not in (int, str):
            connection.close(code=1008, reason="invalid request id")
            return
        if method == "initialize" and request_id is not None:
            if connection in self._clients or (owner and self._owner is not None):
                await self._deny(connection, request_id)
                return
            self._clients[connection] = owner
            if owner:
                self._owner = connection
            await self._reply(connection, request_id, {"result": deepcopy(self._initialize_result)})
            return
        if connection not in self._clients or self._clients[connection] is not owner:
            connection.close(code=1008, reason="client is not initialized")
            return
        if method == "initialized" and request_id is None:
            return
        if method is None:
            if (
                owner
                and connection is self._owner
                and request_id in self._server_requests
                and ("result" in message) != ("error" in message)
            ):
                self._server_requests.remove(request_id)
                await self._engine.send(message)
            else:
                connection.close(code=1008, reason="unexpected response")
            return
        if request_id is None or not isinstance(method, str):
            connection.close(code=1008, reason="invalid request")
            return
        raw_params = message.get("params")
        params = {} if raw_params is None else raw_params
        if not isinstance(params, dict):
            await self._deny(connection, request_id)
            return
        thread_matches = params.get("threadId") == self._thread_id
        try:
            if method == "thread/settings/update" and owner and thread_matches:
                async with self._admission:
                    _generation, reply = await self._policy.update_settings(self._policy.generation, params)
            elif method == "turn/start" and thread_matches and (owner or (self._owner and self._wake_turn(params))):
                async with self._admission:
                    reply = await self._policy.start_turn(self._policy.generation, params)
            elif method == "thread/queue/start" and owner and thread_matches:
                async with self._admission:
                    reply = await self._policy.start_queued(self._policy.generation, params)
            elif self._permitted_read_or_queue(owner, method, params):
                reply = await self._engine.request(method, params)
            else:
                await self._deny(connection, request_id)
                return
        except PolicyFenceError as exc:
            detail = self._policy.poison_reason or str(exc) or "gateway request denied"
            _out.emit(Tag.SESSION, "notify", f"codex-policy-gateway: {method} refused: {detail}", err=True)
            await self._deny(connection, request_id, detail)
            return
        except Exception as exc:
            detail = self._policy.poison_reason or "gateway request denied"
            _out.emit(
                Tag.SESSION,
                "notify",
                f"codex-policy-gateway: {method} failed ({type(exc).__name__}): {detail}",
                err=True,
            )
            await self._deny(connection, request_id, detail)
            return
        await self._reply(connection, request_id, reply)

    @staticmethod
    def _wake_turn(params: dict[str, Any]) -> bool:
        return (
            params.keys() <= {"threadId", "input", "clientUserMessageId"}
            and isinstance(params.get("clientUserMessageId"), str)
            and isinstance(params.get("input"), list)
        )

    def _permitted_read_or_queue(self, owner: bool, method: str, params: dict[str, Any]) -> bool:
        if owner:
            if method in _OWNER_READS:
                return True
            fields = _OWNER_MUTATION_FIELDS.get(method)
            return (
                method in _OWNER_THREAD_METHODS
                and params.get("threadId") == self._thread_id
                and (fields is None or params.keys() <= fields)
            )
        if method == "thread/loaded/list":
            return True
        if method == "account/read":
            return set(params) == {"refreshToken"} and params["refreshToken"] is False
        if params.get("threadId") != self._thread_id:
            return False
        if method in _OBSERVER_THREAD_READS:
            return True
        return method == "thread/queue/add" and self._owner is not None and self._wake_turn(params)
