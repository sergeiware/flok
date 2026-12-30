"""Apply bound policy admission to requests sent to a private Codex engine.

The caller must establish exclusive engine ingress, authenticate its clients,
and provide a genuine effective readback. This adapter is not an authorization
boundary or a launcher integration.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .codex_engine_rpc import EngineRpc, EngineRpcError
from .codex_policy_fence import PolicyFence, Readback


class GatewayPolicy:
    """Connect a thread's admission fence to correlated engine RPC replies."""

    def __init__(self, engine: EngineRpc, fence: PolicyFence, read: Callable[[], Awaitable[Readback]]) -> None:
        self._engine = engine
        self._fence = fence
        self._read = read

    @property
    def generation(self) -> int:
        return self._fence.generation

    @property
    def poison_reason(self) -> str | None:
        return self._fence.poison_reason

    def invalidate(self, reason: str = "session owner disconnected; restart this session") -> None:
        self._fence.invalidate(reason)

    async def start_turn(self, generation: int, params: dict[str, Any]) -> dict[str, Any]:
        async def submit(admitted: dict[str, Any]) -> dict[str, Any]:
            return await self._engine.request("turn/start", admitted)

        return await self._fence.owner_turn(generation, params, self._read, submit)

    async def start_queued(self, generation: int, params: dict[str, Any]) -> dict[str, Any]:
        async def submit(admitted: dict[str, Any]) -> dict[str, Any]:
            return await self._engine.request("thread/queue/start", admitted)

        return await self._fence.owner_queue_start(generation, params, self._read, submit)

    async def update_settings(self, generation: int, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        reply: dict[str, Any] | None = None

        async def apply(admitted: dict[str, Any]) -> None:
            nonlocal reply
            reply = await self._engine.request("thread/settings/update", admitted)
            if "error" in reply or not isinstance(reply.get("result"), dict):
                raise EngineRpcError("engine did not acknowledge the settings update")

        new_generation = await self._fence.owner_settings(generation, params, self._read, apply)
        assert reply is not None
        return new_generation, reply
