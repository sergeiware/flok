"""Correlate requests to one private Codex app-server stdio connection.

The gateway must still authenticate clients and decide which messages may be sent.
This transport does not establish ownership or authorize any request.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any


class EngineRpcError(RuntimeError):
    """The engine refused a request or the transport could not establish its result."""


class EngineRpc:
    """One reader dispatches replies and server-originated messages in wire order."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        on_message: Callable[[dict[str, Any]], None],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._on_message = on_message
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _write(self, message: dict[str, Any]) -> None:
        async with self._write_lock:
            if self._closed:
                raise EngineRpcError("engine connection closed")
            try:
                data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
                self._writer.write(data)
                await self._writer.drain()
            except (OSError, ValueError, TypeError) as exc:
                raise EngineRpcError("engine write failed") from exc

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a request and return its full reply, including an RPC error if present."""
        if self._closed:
            raise EngineRpcError("engine connection closed")
        self._next_id += 1
        request_id = self._next_id
        reply = asyncio.get_running_loop().create_future()
        self._pending[request_id] = reply
        try:
            await self._write({"id": request_id, "method": method, "params": params})
            return await reply
        finally:
            self._pending.pop(request_id, None)
            if not reply.done():
                reply.cancel()

    async def send(self, message: dict[str, Any]) -> None:
        """Send a notification or a response to a server-originated request."""
        await self._write(message)

    def _fail_pending(self, reason: str) -> None:
        self._closed = True
        for future in self._pending.values():
            if not future.done():
                future.set_exception(EngineRpcError(reason))

    async def _read_loop(self) -> None:
        reason = "engine connection closed"
        try:
            while raw := await self._reader.readline():
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("engine message is not an object")
                if "method" in message:
                    self._on_message(message)
                elif type(message.get("id")) is int:
                    future = self._pending.get(message["id"])
                    if future is not None and not future.done():
                        future.set_result(message)
                else:
                    raise ValueError("engine reply has no valid id")
        except Exception as exc:
            reason = f"engine protocol failed ({type(exc).__name__})"
        finally:
            self._fail_pending(reason)

    async def close(self) -> None:
        self._fail_pending("engine connection closed")
        self._reader_task.cancel()
        self._writer.close()
        with contextlib.suppress(OSError):
            await self._writer.wait_closed()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reader_task
