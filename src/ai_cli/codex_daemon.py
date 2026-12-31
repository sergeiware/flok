"""A client for one Codex app-server Unix socket, and the host's shared daemon's address.

Codex keeps one app-server daemon per user that every client of the account can reach through
remote control. Its protocol is JSON objects over a WebSocket: a request carries ``id`` and
``method``, a reply the same ``id``, and a notification only ``method``.

Design: docs/designs/codex-headless-sessions.md.
"""

from __future__ import annotations

import asyncio
import json
import math
import socket
import uuid
from pathlib import Path

import psutil

from .codex_session import codex_home

CLIENT_INFO = {"name": "ai-cli-utils", "version": "1"}
MAX_FRAME_BYTES = 256 * 1024 * 1024
"""A resumed thread's reply can carry its whole history."""
REQUEST_SECONDS = 60.0


class DaemonLost(ConnectionError):
    """The app-server closed the connection or cannot be reached."""


class Refused(RuntimeError):
    """The app-server answered a request with an error."""


def socket_path() -> Path:
    return codex_home() / "app-server-control" / "app-server-control.sock"


async def connect(path: Path | str, *, max_frame_bytes: int = MAX_FRAME_BYTES):
    """A raw WebSocket connection to the app-server at ``path``, not yet initialized."""
    from tornado.httpclient import HTTPClientError
    from tornado.netutil import Resolver
    from tornado.websocket import WebSocketError, websocket_connect

    class UnixResolver(Resolver):
        async def resolve(self, host, port, family=socket.AF_UNSPEC):
            return [(socket.AF_UNIX, str(path))]

    try:
        return await websocket_connect(
            "ws://localhost/", resolver=UnixResolver(), max_message_size=max_frame_bytes, connect_timeout=5
        )
    except (OSError, HTTPClientError, WebSocketError) as exc:
        raise DaemonLost(f"no Codex app-server answers at {path}") from exc


class Client:
    """One initialized connection. Replies resolve their request; every other frame is an event."""

    def __init__(self, connection) -> None:
        self._connection = connection
        self._next = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self.events: asyncio.Queue[dict | None] = asyncio.Queue()
        """Notifications and server requests in order, then ``None`` once the connection is lost."""
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def open(cls, path: Path | str) -> Client:
        client = cls(await connect(path))
        try:
            await client.call("initialize", {"clientInfo": CLIENT_INFO, "capabilities": {"experimentalApi": True}})
            await client._write({"method": "initialized"})
        except BaseException:
            await client.close()
            raise
        return client

    async def _read(self) -> None:
        try:
            while (raw := await self._connection.read_message()) is not None:
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if "method" in frame:
                    self.events.put_nowait(frame)
                elif isinstance(number := frame.get("id"), int):
                    waiter = self._waiting.pop(number, None)
                    if waiter is not None and not waiter.done():
                        waiter.set_result(frame)
        finally:
            for waiter in self._waiting.values():
                if not waiter.done():
                    waiter.set_exception(DaemonLost("the Codex app-server closed the connection"))
            self._waiting.clear()
            self.events.put_nowait(None)

    async def _write(self, frame: dict) -> None:
        from tornado.websocket import WebSocketClosedError

        try:
            await self._connection.write_message(json.dumps(frame))
        except WebSocketClosedError as exc:
            raise DaemonLost("the Codex app-server closed the connection") from exc

    async def call(self, method: str, params: dict | None, *, seconds: float = REQUEST_SECONDS) -> dict:
        if self._reader.done():
            raise DaemonLost("the Codex app-server closed the connection")
        self._next += 1
        request_id = self._next
        waiter = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = waiter
        try:
            frame = {"id": request_id, "method": method}
            if params is not None:
                frame["params"] = params
            await self._write(frame)
            async with asyncio.timeout(seconds):
                reply = await waiter
        except TimeoutError as exc:
            raise DaemonLost(f"the Codex app-server did not answer {method} within {seconds:.0f}s") from exc
        finally:
            self._waiting.pop(request_id, None)
        if "error" in reply:
            error = reply["error"]
            raise Refused(str(error.get("message", error)) if isinstance(error, dict) else str(error))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    async def close(self) -> None:
        self._connection.close()
        self._reader.cancel()
        await asyncio.gather(self._reader, return_exceptions=True)


async def loaded_threads(client: Client) -> list[str]:
    """Every thread the app-server holds in memory, over all pages."""
    threads: list[str] = []
    params: dict = {"limit": 100}
    seen: set[str] = set()
    while True:
        page = await client.call("thread/loaded/list", dict(params))
        data = page.get("data")
        if not isinstance(data, list) or any(not isinstance(entry, str) for entry in data):
            raise Refused("the loaded thread list could not be read")
        threads.extend(data)
        cursor = page.get("nextCursor")
        if cursor is None or cursor == "":
            return threads
        if not isinstance(cursor, str) or cursor in seen:
            raise Refused("the loaded thread list does not end")
        seen.add(cursor)
        params["cursor"] = cursor


async def thread_absent_from_daemon(client: Client, thread: str, pid: int, started_at: float) -> bool:
    """Prove absence only on the named daemon, not on other servers or hosts."""
    try:
        if (
            str(uuid.UUID(thread)) != thread
            or type(pid) is not int
            or pid <= 1
            or type(started_at) not in (int, float)
            or not math.isfinite(started_at)
            or psutil.Process(pid).create_time() != started_at
        ):
            return False
        before = await client.call("server/diagnostics", {})
        if (
            not isinstance(before, dict)
            or not isinstance(before.get("process"), dict)
            or type(before["process"].get("id")) is not int
            or before["process"]["id"] != pid
        ):
            return False
        loaded = await loaded_threads(client)
        after = await client.call("server/diagnostics", {})
        return (
            isinstance(after, dict)
            and isinstance(after.get("process"), dict)
            and type(after["process"].get("id")) is int
            and after["process"]["id"] == pid
            and psutil.Process(pid).create_time() == started_at
            and thread not in loaded
        )
    except (DaemonLost, Refused, OSError, ValueError, TypeError, psutil.Error):
        return False


async def remote_control_connected(client: Client) -> bool:
    """Read whether this daemon's remote-control connection is established."""
    status = await client.call("remoteControl/status/read", None)
    return status.get("status") == "connected"


async def _answers(path: Path) -> None:
    client = await Client.open(path)
    await client.close()


def unreachable(path: Path | None = None) -> str | None:
    """Why the shared daemon cannot serve a session now, else ``None``."""
    path = path or socket_path()
    if not path.exists():
        return f"no shared Codex daemon runs here ({path} does not exist)"
    try:
        asyncio.run(_answers(path))
    except (DaemonLost, Refused, OSError) as exc:
        return str(exc)
    return None
