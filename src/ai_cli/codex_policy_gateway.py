"""Run the local Codex policy gateway mediating a private stdio app-server.

The launcher spawns this process as the trampoline's direct child so the gateway's Unix
socket authenticates the exec'd TUI as the kernel-proved owner while observers (such as a
notification publisher) connect with restricted read/wake privileges. Both fresh threads
and resumed or forked threads are pinned to the launcher's selected sandbox and approval
policy.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import sys
import tomllib
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import output as _out
from .codex_control import live
from .codex_engine_rpc import EngineRpc
from .codex_gateway_dispatch import (
    _OBSERVER_THREAD_READS,
    _OWNER_MUTATION_FIELDS,
    _OWNER_READS,
    _OWNER_THREAD_METHODS,
    BoundGatewayDispatcher,
)
from .codex_gateway_ingress import GatewayIngress, GatewaySocket
from .codex_gateway_policy import GatewayPolicy
from .codex_policy_fence import PolicyFence, PolicyFenceError, Readback
from .codex_policy_readback import _is_codex_thread_viz_root, capture_policy_readback, sandbox_matches
from .output import Tag

_READONLY_SANDBOX = {"type": "readOnly", "networkAccess": False}
_OWNER_ANY_THREAD_READS = frozenset({"thread/read", "thread/turns/list", "thread/items/list"})
_SETTINGS_NOTIFY_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class LaunchPolicy:
    """Policy overrides extracted from the launcher's app-server ``-c`` arguments."""

    sandbox_mode: str | None = None
    approval_policy: str | None = None
    writable_roots: tuple[str, ...] | None = None
    network_access: bool | None = None
    exclude_tmpdir_env_var: bool | None = None
    exclude_slash_tmp: bool | None = None


def _parse_toml_value(raw: str) -> Any:
    try:
        return tomllib.loads(f"v = {raw}")["v"]
    except ValueError:
        return raw


def parse_launch_policy(engine_cmd: Sequence[str]) -> LaunchPolicy:
    """Extract sandbox and approval overrides from ``-c`` flags before ``app-server``."""
    sandbox_mode: str | None = None
    approval_policy: str | None = None
    writable_roots: tuple[str, ...] | None = None
    network_access: bool | None = None
    exclude_tmpdir_env_var: bool | None = None
    exclude_slash_tmp: bool | None = None

    idx = 0
    total = len(engine_cmd)
    while idx < total:
        token = engine_cmd[idx]
        if token == "app-server":
            break
        assignment: str | None = None
        if token in {"-c", "--config"} and idx + 1 < total:
            assignment = engine_cmd[idx + 1]
            idx += 2
        elif token.startswith("--config="):
            assignment = token.split("=", 1)[1]
            idx += 1
        else:
            idx += 1
            continue
        key, sep, raw_value = assignment.partition("=")
        if not sep:
            continue
        name = key.strip()
        value = _parse_toml_value(raw_value.strip())
        if name == "sandbox_mode" and isinstance(value, str):
            sandbox_mode = value
        elif name == "approval_policy" and isinstance(value, str):
            approval_policy = value
        elif name == "sandbox_workspace_write.writable_roots" and isinstance(value, list):
            if all(isinstance(item, str) for item in value):
                writable_roots = tuple(value)
        elif name == "sandbox_workspace_write.network_access" and isinstance(value, bool):
            network_access = value
        elif name == "sandbox_workspace_write.exclude_tmpdir_env_var" and isinstance(value, bool):
            exclude_tmpdir_env_var = value
        elif name == "sandbox_workspace_write.exclude_slash_tmp" and isinstance(value, bool):
            exclude_slash_tmp = value

    return LaunchPolicy(
        sandbox_mode=sandbox_mode,
        approval_policy=approval_policy,
        writable_roots=writable_roots,
        network_access=network_access,
        exclude_tmpdir_env_var=exclude_tmpdir_env_var,
        exclude_slash_tmp=exclude_slash_tmp,
    )


def desired_sandbox_policy(policy: LaunchPolicy, config_result: dict[str, Any]) -> dict[str, Any] | None:
    """Build the JSON-RPC ``sandboxPolicy`` dict implied by ``policy`` and server config."""
    if policy.sandbox_mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if policy.sandbox_mode == "read-only":
        return dict(_READONLY_SANDBOX)
    if policy.sandbox_mode == "workspace-write":
        cfg = config_result.get("config") if isinstance(config_result, dict) else None
        sww = cfg.get("sandbox_workspace_write") if isinstance(cfg, dict) else None
        sww = sww if isinstance(sww, dict) else {}
        roots = (
            list(policy.writable_roots) if policy.writable_roots is not None else list(sww.get("writable_roots") or [])
        )
        net = policy.network_access if policy.network_access is not None else bool(sww.get("network_access", False))
        ex_tmp = (
            policy.exclude_tmpdir_env_var
            if policy.exclude_tmpdir_env_var is not None
            else bool(sww.get("exclude_tmpdir_env_var", False))
        )
        ex_slash = (
            policy.exclude_slash_tmp
            if policy.exclude_slash_tmp is not None
            else bool(sww.get("exclude_slash_tmp", False))
        )
        return {
            "type": "workspaceWrite",
            "writableRoots": roots,
            "networkAccess": net,
            "excludeTmpdirEnvVar": ex_tmp,
            "excludeSlashTmp": ex_slash,
        }
    return None


_sandbox_matches = sandbox_matches


def _sandbox_mode_for_policy(sandbox_policy: dict[str, Any] | None) -> str | None:
    if not isinstance(sandbox_policy, dict):
        return None
    kind = sandbox_policy.get("type")
    if kind == "readOnly":
        return "read-only"
    if kind == "workspaceWrite":
        return "workspace-write"
    if kind == "dangerFullAccess":
        return "danger-full-access"
    return None


def _strip_thread_viz_root(sandbox_policy: dict[str, Any], thread_id: str | None) -> dict[str, Any]:
    cleaned = deepcopy(sandbox_policy)
    if cleaned.get("type") == "workspaceWrite" and isinstance(cleaned.get("writableRoots"), list):
        cleaned["writableRoots"] = [
            root
            for root in cleaned["writableRoots"]
            if not (isinstance(root, str) and _is_codex_thread_viz_root(root, thread_id))
        ]
    return cleaned


def _policy_matches(result: dict[str, Any], desired_sp: dict[str, Any] | None, desired_ap: Any) -> bool:
    cwd = result.get("cwd") if isinstance(result.get("cwd"), str) else None
    thread = result.get("thread")
    thread_id = thread.get("id") if isinstance(thread, dict) and isinstance(thread.get("id"), str) else None
    if desired_sp is not None and not sandbox_matches(result.get("sandbox"), desired_sp, cwd, thread_id):
        return False
    return not (desired_ap is not None and result.get("approvalPolicy") != desired_ap)


def _is_no_rollout_error(error: object) -> bool:
    if not isinstance(error, dict):
        return False
    msg = str(error.get("message", "")).lower()
    return "no rollout" in msg or "rollout not found" in msg


def _is_auxiliary_readonly_start(params: dict[str, Any]) -> bool:
    return params.get("permissions") == ":read-only"


def _apply_settings_notification(base: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    updated = deepcopy(base)
    if "cwd" in state:
        updated["cwd"] = state["cwd"]
    if "approvalPolicy" in state:
        updated["approvalPolicy"] = state["approvalPolicy"]
    if "approvalsReviewer" in state:
        updated["approvalsReviewer"] = state["approvalsReviewer"]
    if "sandboxPolicy" in state:
        updated["sandbox"] = state["sandboxPolicy"]
    if "activePermissionProfile" in state:
        updated["activePermissionProfile"] = state["activePermissionProfile"]
    environments = state.get("environments")
    if isinstance(environments, list) and len(environments) == 1 and isinstance(environments[0], dict):
        roots = environments[0].get("runtimeWorkspaceRoots")
        if isinstance(roots, list):
            updated["runtimeWorkspaceRoots"] = deepcopy(roots)
    return updated


def gateway_command(socket_path: str, owner: dict[str, Any], engine_cmd: Sequence[str]) -> list[str]:
    """Build the subprocess argv that launches this gateway around ``engine_cmd``."""
    return [
        sys.executable,
        "-m",
        "ai_cli.codex_policy_gateway",
        "--socket",
        socket_path,
        "--owner-json",
        json.dumps(owner, separators=(",", ":")),
        "--",
        *engine_cmd,
    ]


@dataclass
class _BoundThread:
    thread_id: str
    cwd: str | None
    has_rollout: bool
    last_readback: dict[str, Any]
    policy: GatewayPolicy
    admission: asyncio.Lock = field(default_factory=asyncio.Lock)


class PolicyGatewaySession:
    """Coordinate startup, per-thread policy binding, and dispatch for one Codex session."""

    def __init__(
        self,
        engine: EngineRpc,
        owner: dict[str, Any],
        policy: LaunchPolicy,
        initialize_result: dict[str, Any],
    ) -> None:
        self._engine = engine
        self._owner = owner
        self._policy = policy
        self._initialize_result = deepcopy(initialize_result)
        self._clients: dict[GatewaySocket, bool] = {}
        self._owner_conn: GatewaySocket | None = None
        self._server_requests: set[int | str] = set()
        self._threads: dict[str, _BoundThread] = {}
        self._remembered_policies: dict[str, tuple[dict[str, Any], Any]] = {}
        self._aux_readonly_threads: dict[str, dict[str, Any]] = {}
        self._last_owner_choice: tuple[dict[str, Any], Any] | None = None
        self._settings_notify_waiter: tuple[str, asyncio.Future[dict[str, Any]]] | None = None
        self._bind_lock = asyncio.Lock()
        self._outbound: set[asyncio.Task[None]] = set()

    def _invalidate_all_threads(self, reason: str = "session owner disconnected; restart this session") -> None:
        for bound in self._threads.values():
            bound.policy.invalidate(reason)

    def disconnect(self, connection: GatewaySocket) -> None:
        self._clients.pop(connection, None)
        if connection is self._owner_conn:
            self._owner_conn = None
            self._server_requests.clear()
            self._invalidate_all_threads()

    def on_engine_message(self, message: dict[str, Any]) -> None:
        if message.get("method") == "thread/settings/updated" and isinstance(message.get("params"), dict):
            notif_tid = message["params"].get("threadId")
            state = message["params"].get("threadSettings")
            if isinstance(state, dict):
                waiter = self._settings_notify_waiter
                if waiter is not None and waiter[0] == notif_tid and not waiter[1].done():
                    waiter[1].set_result(deepcopy(state))
                if isinstance(notif_tid, str) and notif_tid in self._threads:
                    bound = self._threads[notif_tid]
                    bound.last_readback = _apply_settings_notification(bound.last_readback, state)

        request_id = message.get("id")
        if "method" not in message:
            self._invalidate_all_threads("malformed engine message; restart this session")
            return
        if request_id is not None:
            if type(request_id) not in (str, int) or self._owner_conn is None or request_id in self._server_requests:
                self._invalidate_all_threads("unroutable server request; restart this session")
                return
            self._server_requests.add(request_id)
            targets: tuple[GatewaySocket, ...] = (self._owner_conn,)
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

    async def _reply(self, connection: GatewaySocket, request_id: int | str, reply: dict[str, Any]) -> None:
        response = dict(reply)
        response["id"] = request_id
        await connection.write_message(response)

    async def _deny(
        self, connection: GatewaySocket, request_id: int | str, message: str = "gateway request denied"
    ) -> None:
        await self._reply(connection, request_id, {"error": {"code": -32001, "message": message}})

    async def _read_config(self, cwd: str | None) -> dict[str, Any]:
        params: dict[str, Any] = {"cwd": cwd} if cwd else {}
        reply = await self._engine.request("config/read", params)
        result = reply.get("result")
        if "error" in reply or not isinstance(result, dict):
            raise RuntimeError("config/read failed")
        return result

    async def _readback_for(self, thread_id: str) -> Readback:
        bound = self._threads.get(thread_id)
        if bound is None:
            raise RuntimeError("thread policy readback unavailable")
        resume = await self._engine.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
        if "error" not in resume and isinstance(resume.get("result"), dict):
            bound.has_rollout = True
            bound.last_readback = deepcopy(resume["result"])
        elif not bound.has_rollout and _is_no_rollout_error(resume.get("error")):
            pass
        else:
            raise RuntimeError(f"thread policy readback failed: {resume.get('error')}")
        response = deepcopy(bound.last_readback)
        config = await self._read_config(response.get("cwd") or bound.cwd)
        return response, config, {}

    async def _enforce_and_bind(
        self,
        result: dict[str, Any],
        *,
        has_rollout: bool,
        desired_sp_override: dict[str, Any] | None = None,
        desired_ap_override: Any = None,
    ) -> dict[str, Any]:
        thread = result.get("thread")
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), str) or not thread["id"]:
            raise RuntimeError("engine did not return a thread id")
        thread_id = thread["id"]
        cwd = result.get("cwd") if isinstance(result.get("cwd"), str) else None
        config = await self._read_config(cwd)
        desired_sp = (
            deepcopy(desired_sp_override)
            if desired_sp_override is not None
            else desired_sandbox_policy(self._policy, config)
        )
        desired_ap = deepcopy(desired_ap_override) if desired_ap_override is not None else self._policy.approval_policy

        effective = deepcopy(result)
        rollout_present = has_rollout
        if not _policy_matches(effective, desired_sp, desired_ap):
            update_params: dict[str, Any] = {"threadId": thread_id}
            if desired_sp is not None:
                update_params["sandboxPolicy"] = desired_sp
            if desired_ap is not None:
                update_params["approvalPolicy"] = desired_ap
            loop = asyncio.get_running_loop()
            notif_future: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._settings_notify_waiter = (thread_id, notif_future)
            try:
                upd = await self._engine.request("thread/settings/update", update_params)
                if "error" in upd:
                    raise RuntimeError(f"thread/settings/update failed: {upd['error']}")
                reread = await self._engine.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
                if "error" not in reread and isinstance(reread.get("result"), dict):
                    effective = deepcopy(reread["result"])
                    rollout_present = True
                elif _is_no_rollout_error(reread.get("error")):
                    try:
                        notif_state = await asyncio.wait_for(notif_future, timeout=_SETTINGS_NOTIFY_TIMEOUT_SECONDS)
                    except TimeoutError as exc:
                        raise RuntimeError(
                            "server did not confirm updated policy via thread/resume or thread/settings/updated"
                        ) from exc
                    effective = _apply_settings_notification(effective, notif_state)
                    rollout_present = False
                else:
                    raise RuntimeError(f"policy verification readback failed: {reread.get('error')}")
            finally:
                self._settings_notify_waiter = None

        if not _policy_matches(effective, desired_sp, desired_ap):
            raise RuntimeError(
                f"effective server policy does not match launch policy "
                f"(actual_sandbox={effective.get('sandbox')}, desired_sandbox={desired_sp}, "
                f"actual_approval={effective.get('approvalPolicy')}, desired_approval={desired_ap})"
            )

        readback = capture_policy_readback(effective, config, {})
        fence = PolicyFence(readback, lambda: live(self._owner))
        gateway_policy = GatewayPolicy(self._engine, fence, lambda tid=thread_id: self._readback_for(tid))
        bound_cwd = effective.get("cwd") if isinstance(effective.get("cwd"), str) else cwd
        self._threads[thread_id] = _BoundThread(
            thread_id=thread_id,
            cwd=bound_cwd,
            has_rollout=rollout_present,
            last_readback=deepcopy(effective),
            policy=gateway_policy,
        )
        if isinstance(effective.get("sandbox"), dict):
            self._remembered_policies[thread_id] = (
                _strip_thread_viz_root(effective["sandbox"], thread_id),
                deepcopy(effective.get("approvalPolicy")),
            )
        return effective

    async def _handle_primary_open(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        forwarded = deepcopy(params)
        desired_sp_override: dict[str, Any] | None = None
        desired_ap_override: Any = None
        source_tid = params.get("threadId")
        if method in {"thread/fork", "thread/resume"} and isinstance(source_tid, str):
            if source_tid in self._threads:
                source_rb = self._threads[source_tid].last_readback
                source_sp = source_rb.get("sandbox")
                if isinstance(source_sp, dict):
                    desired_sp_override = (
                        _strip_thread_viz_root(source_sp, source_tid)
                        if method == "thread/fork"
                        else deepcopy(source_sp)
                    )
                desired_ap_override = deepcopy(source_rb.get("approvalPolicy"))
            elif source_tid in self._remembered_policies:
                desired_sp_override, desired_ap_override = deepcopy(self._remembered_policies[source_tid])
        elif method == "thread/start" and self._last_owner_choice is not None:
            desired_sp_override, desired_ap_override = deepcopy(self._last_owner_choice)

        target_mode = (
            _sandbox_mode_for_policy(desired_sp_override)
            if desired_sp_override is not None
            else self._policy.sandbox_mode
        )
        target_ap = desired_ap_override if desired_ap_override is not None else self._policy.approval_policy

        if target_mode is not None:
            forwarded["sandbox"] = target_mode
            forwarded["permissions"] = None
        if target_ap is not None:
            forwarded["approvalPolicy"] = target_ap
        reply = await self._engine.request(method, forwarded)
        if "error" in reply or not isinstance(reply.get("result"), dict):
            return reply
        effective = await self._enforce_and_bind(
            reply["result"],
            has_rollout=(method == "thread/resume"),
            desired_sp_override=desired_sp_override,
            desired_ap_override=desired_ap_override,
        )
        return {"result": effective}

    async def _handle_auxiliary_readonly_start(self, params: dict[str, Any]) -> dict[str, Any]:
        requested_sandbox = params.get("sandbox")
        if requested_sandbox is not None and requested_sandbox != "read-only":
            raise RuntimeError("auxiliary read-only thread requested non-read-only sandbox")
        reply = await self._engine.request("thread/start", params)
        if "error" in reply or not isinstance(reply.get("result"), dict):
            return reply
        result = reply["result"]
        if result.get("sandbox") != _READONLY_SANDBOX:
            raise RuntimeError("auxiliary read-only thread did not attest readOnly sandbox")
        thread = result.get("thread")
        tid = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(tid, str) or not tid:
            raise RuntimeError("auxiliary read-only thread returned no thread id")
        self._aux_readonly_threads[tid] = {
            "cwd": result.get("cwd"),
            "approvalPolicy": result.get("approvalPolicy"),
        }
        return reply

    def _aux_turn_allowed(self, tid: str, params: dict[str, Any]) -> bool:
        recorded = self._aux_readonly_threads.get(tid)
        if recorded is None:
            return False
        if any(
            params.get(key) is not None
            for key in ("sandboxPolicy", "permissions", "runtimeWorkspaceRoots", "environments")
        ):
            return False
        for key in ("approvalPolicy", "cwd"):
            requested = params.get(key)
            if requested is not None and requested != recorded.get(key):
                return False
        return True

    def _permitted_read_or_queue(self, owner: bool, method: str, params: dict[str, Any]) -> bool:
        tid = params.get("threadId")
        if owner:
            if method in _OWNER_READS:
                return True
            if method in _OWNER_ANY_THREAD_READS and isinstance(tid, str) and tid:
                return True
            if not isinstance(tid, str) or tid not in self._threads:
                return False
            fields = _OWNER_MUTATION_FIELDS.get(method)
            return method in _OWNER_THREAD_METHODS and (fields is None or params.keys() <= fields)
        if method == "thread/loaded/list":
            return True
        if method == "account/read":
            return set(params) == {"refreshToken"} and params["refreshToken"] is False
        if not isinstance(tid, str) or tid not in self._threads:
            return False
        if method in _OBSERVER_THREAD_READS:
            return True
        return (
            method == "thread/queue/add" and self._owner_conn is not None and BoundGatewayDispatcher._wake_turn(params)
        )

    async def __call__(self, owner: bool, message: dict[str, Any], connection: GatewaySocket) -> None:
        method = message.get("method")
        request_id = message.get("id")
        if request_id is not None and type(request_id) not in (int, str):
            connection.close(code=1008, reason="invalid request id")
            return
        if method == "initialize" and request_id is not None:
            if connection in self._clients or (owner and self._owner_conn is not None):
                await self._deny(connection, request_id)
                return
            self._clients[connection] = owner
            if owner:
                self._owner_conn = connection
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
                and connection is self._owner_conn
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

        if owner and method == "thread/start" and _is_auxiliary_readonly_start(params):
            try:
                reply = await self._handle_auxiliary_readonly_start(params)
            except Exception as exc:
                _out.emit(
                    Tag.SESSION,
                    "notify",
                    f"codex-policy-gateway: auxiliary thread/start refused: {exc}",
                    err=True,
                )
                await self._deny(connection, request_id, str(exc))
                return
            await self._reply(connection, request_id, reply)
            return

        if (
            owner
            and method == "turn/start"
            and isinstance(params.get("threadId"), str)
            and params["threadId"] in self._aux_readonly_threads
        ):
            tid = params["threadId"]
            if not self._aux_turn_allowed(tid, params):
                detail = "auxiliary read-only turn cannot change sandbox, permissions, approvalPolicy, cwd, or roots"
                _out.emit(Tag.SESSION, "notify", f"codex-policy-gateway: {detail}", err=True)
                await self._deny(connection, request_id, detail)
                return
            reply = await self._engine.request(method, params)
            await self._reply(connection, request_id, reply)
            return

        if owner and method in {"thread/start", "thread/resume", "thread/fork"}:
            async with self._bind_lock:
                try:
                    reply = await self._handle_primary_open(method, params)
                except Exception as exc:
                    detail = f"cannot enforce launch policy on {method}: {exc}"
                    _out.emit(Tag.SESSION, "notify", f"codex-policy-gateway: {detail}", err=True)
                    await self._deny(connection, request_id, detail)
                    return
            await self._reply(connection, request_id, reply)
            return

        tid = params.get("threadId")
        bound = self._threads.get(tid) if isinstance(tid, str) else None
        try:
            if method == "thread/settings/update" and owner and bound is not None:
                async with bound.admission:
                    _generation, reply = await bound.policy.update_settings(bound.policy.generation, params)
                    if "error" not in reply and isinstance(bound.last_readback.get("sandbox"), dict):
                        choice = (
                            _strip_thread_viz_root(bound.last_readback["sandbox"], bound.thread_id),
                            deepcopy(bound.last_readback.get("approvalPolicy")),
                        )
                        self._remembered_policies[bound.thread_id] = choice
                        self._last_owner_choice = deepcopy(choice)
            elif (
                method == "turn/start"
                and bound is not None
                and (owner or (self._owner_conn is not None and BoundGatewayDispatcher._wake_turn(params)))
            ):
                async with bound.admission:
                    reply = await bound.policy.start_turn(bound.policy.generation, params)
            elif method == "thread/queue/start" and owner and bound is not None:
                async with bound.admission:
                    reply = await bound.policy.start_queued(bound.policy.generation, params)
            elif self._permitted_read_or_queue(owner, method, params):
                reply = await self._engine.request(method, params)
                if owner and method == "thread/unsubscribe" and isinstance(tid, str) and "error" not in reply:
                    self._threads.pop(tid, None)
            else:
                await self._deny(connection, request_id)
                return
        except PolicyFenceError as exc:
            detail = (bound.policy.poison_reason if bound is not None else None) or str(exc) or "gateway request denied"
            _out.emit(Tag.SESSION, "notify", f"codex-policy-gateway: {method} refused: {detail}", err=True)
            await self._deny(connection, request_id, detail)
            return
        except Exception as exc:
            detail = (bound.policy.poison_reason if bound is not None else None) or "gateway request denied"
            _out.emit(
                Tag.SESSION,
                "notify",
                f"codex-policy-gateway: {method} failed ({type(exc).__name__}): {detail}",
                err=True,
            )
            await self._deny(connection, request_id, detail)
            return
        await self._reply(connection, request_id, reply)


async def run_gateway(socket_path: Path, owner: dict[str, Any], engine_cmd: Sequence[str]) -> int:
    """Spawn the private stdio app-server and serve the policy gateway until stopped."""
    policy = parse_launch_policy(engine_cmd)
    proc = await asyncio.create_subprocess_exec(
        *engine_cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=64 * 1024 * 1024,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    session_holder: list[PolicyGatewaySession] = []

    def on_engine_message(message: dict[str, Any]) -> None:
        if session_holder:
            session_holder[0].on_engine_message(message)

    engine = EngineRpc(proc.stdout, proc.stdin, on_engine_message)
    ingress: GatewayIngress | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    try:
        init_reply = await engine.request(
            "initialize",
            {
                "clientInfo": {"name": "flok-codex-gateway", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        init_result = init_reply.get("result")
        if "error" in init_reply or not isinstance(init_result, dict):
            _out.emit(
                Tag.SESSION,
                "notify",
                f"codex-policy-gateway: engine initialize failed: {init_reply.get('error') or init_reply}",
                err=True,
            )
            return 1
        await engine.send({"method": "initialized"})
        session = PolicyGatewaySession(engine, owner, policy, init_result)
        session_holder.append(session)
        ingress = GatewayIngress(socket_path, owner, session, on_disconnect=session.disconnect)

        async def watch_owner() -> None:
            while live(owner):
                await asyncio.sleep(1.0)
            stop.set()

        proc_wait = asyncio.create_task(proc.wait())
        stop_wait = asyncio.create_task(stop.wait())
        owner_wait = asyncio.create_task(watch_owner())
        done, pending = await asyncio.wait({proc_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        owner_wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await owner_wait
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return 0 if stop_wait in done else (proc.returncode or 1)
    finally:
        if ingress is not None:
            await ingress.close()
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        await engine.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Codex policy gateway.")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--owner-json", required=True)
    parser.add_argument("engine", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)
    engine_cmd = list(ns.engine)
    if engine_cmd and engine_cmd[0] == "--":
        engine_cmd = engine_cmd[1:]
    if not engine_cmd:
        return 2
    owner = json.loads(ns.owner_json)
    return asyncio.run(run_gateway(Path(ns.socket), owner, engine_cmd))


if __name__ == "__main__":
    raise SystemExit(main())
