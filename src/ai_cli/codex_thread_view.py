"""A private socket that shows one thread of the shared Codex daemon.

A notification publisher works with an app-server that belongs to one session and holds one
thread. A headless session's thread lives in the shared daemon beside every other session's,
so this process stands in: it listens on the publisher's socket, forwards to the daemon, and
answers only for the thread the session's slot record confirms.

Design: docs/designs/codex-headless-sessions.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from . import codex_daemon
from .codex_session import LAUNCH_TOKEN_ENV, SLOT_RECORD_ENV, _read

THREAD_REQUESTS = frozenset(
    {
        "thread/goal/clear",
        "thread/goal/get",
        "thread/goal/set",
        "thread/items/list",
        "thread/queue/add",
        "thread/queue/list",
        "thread/read",
        "turn/interrupt",
        "turn/start",
        "turn/steer",
    }
)
"""Requests that act on the thread they name; the daemon ignores a thread id given to any other."""
UNSCOPED_REQUESTS = frozenset({"initialize", "account/read", "account/rateLimits/read"})
"""Requests that name no thread and change nothing."""
REFUSED = -32600
_PARENT_POLL_SECONDS = 1.0


def confirmed_thread(record: Path, token: str) -> str | None:
    """The thread this launch confirmed, or ``None`` before that or once another launch holds the slot."""
    try:
        doc = _read(record)
        if doc["phase"] != "confirmed" or doc["in_flight"]["token"] != token:
            return None
        return doc["thread_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Gate:
    """Decides, for one client, what passes between it and the daemon."""

    def __init__(self, thread: Callable[[], str | None], *, to_client: Callable, to_daemon: Callable) -> None:
        self._thread = thread
        self._to_client = to_client
        self._to_daemon = to_daemon
        self._prefix = f"view-{uuid.uuid4()}-"
        self._listing: dict[str, tuple[object, frozenset[str]]] = {}
        """Own request id to the client request id and cursors already visited."""

    def _own(self, params: object) -> bool:
        thread = self._thread()
        return thread is not None and isinstance(params, dict) and params.get("threadId") == thread

    async def _refuse(self, request_id: object, reason: str) -> None:
        await self._to_client({"id": request_id, "error": {"code": REFUSED, "message": reason}})

    async def _list(self, request_id: object, cursor: str = "", seen: frozenset[str] = frozenset()) -> None:
        own = f"{self._prefix}{len(self._listing)}-{uuid.uuid4()}"
        self._listing[own] = (request_id, seen)
        params: dict = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        await self._to_daemon({"id": own, "method": "thread/loaded/list", "params": params})

    async def from_client(self, frame: object) -> None:
        if not isinstance(frame, dict) or "method" not in frame:
            return
        method, request_id = frame["method"], frame.get("id")
        if request_id is None:
            if method == "initialized":
                await self._to_daemon(frame)
            return
        params = frame.get("params")
        if method == "thread/loaded/list":
            await self._list(request_id)
        elif method in UNSCOPED_REQUESTS or (method in THREAD_REQUESTS and self._own(params)):
            await self._to_daemon(frame)
        else:
            await self._refuse(request_id, "this socket serves only its own session's thread")

    async def from_daemon(self, frame: object) -> None:
        if not isinstance(frame, dict):
            return
        if "method" in frame:
            if self._own(frame.get("params")):
                await self._to_client(frame)
            return
        listing = self._listing.pop(frame["id"], None) if isinstance(frame.get("id"), str) else None
        if listing is None:
            await self._to_client(frame)
            return
        request_id, seen = listing
        page = frame.get("result")
        data = page.get("data") if isinstance(page, dict) else None
        if not isinstance(page, dict) or not isinstance(data, list) or any(not isinstance(item, str) for item in data):
            await self._refuse(request_id, "the daemon's loaded thread list could not be read")
            return
        thread, cursor = self._thread(), page.get("nextCursor")
        if cursor is not None and not isinstance(cursor, str):
            await self._refuse(request_id, "the daemon's loaded thread cursor is invalid")
        elif thread in data or cursor is None or cursor == "":
            found = [thread] if thread in data else []
            await self._to_client({"id": request_id, "result": {"data": found, "nextCursor": None}})
        elif cursor in seen:
            await self._refuse(request_id, "the daemon's loaded thread list does not end")
        else:
            await self._list(request_id, cursor, seen | {cursor})


def application(daemon: Path, thread: Callable[[], str | None]):
    from tornado.web import Application
    from tornado.websocket import WebSocketClosedError, WebSocketHandler

    class View(WebSocketHandler):
        def check_origin(self, origin: str) -> bool:
            return False

        async def open(self, *args: str, **kwargs: str) -> None:
            self._pump = None
            try:
                self._daemon = await codex_daemon.connect(daemon)
            except codex_daemon.DaemonLost:
                self.close(1011, "the Codex daemon does not answer")
                return
            self._gate = Gate(thread, to_client=self._send, to_daemon=self._forward)
            self._pump = asyncio.create_task(self._from_daemon())

        async def _send(self, frame: dict) -> None:
            try:
                await self.write_message(json.dumps(frame))
            except WebSocketClosedError:
                self.on_close()

        async def _forward(self, frame: dict) -> None:
            try:
                await self._daemon.write_message(json.dumps(frame))
            except WebSocketClosedError:
                self.close(1011, "the Codex daemon went away")

        async def _from_daemon(self) -> None:
            while (raw := await self._daemon.read_message()) is not None:
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                await self._gate.from_daemon(frame)
            self.close(1011, "the Codex daemon went away")

        async def on_message(self, message: str | bytes) -> None:
            if self._pump is None:
                return
            try:
                frame = json.loads(message)
            except ValueError:
                return
            await self._gate.from_client(frame)

        def on_close(self) -> None:
            if self._pump is not None:
                self._pump.cancel()
                self._daemon.close()

    return Application([(r"/.*", View)], websocket_max_message_size=codex_daemon.MAX_FRAME_BYTES)


async def serve(listen: Path, daemon: Path, thread: Callable[[], str | None]) -> None:
    """Serve until SIGTERM, or until the process that started this one is gone."""
    from tornado.httpserver import HTTPServer
    from tornado.netutil import bind_unix_socket

    server = HTTPServer(application(daemon, thread))
    server.add_socket(bind_unix_socket(str(listen), mode=0o600))
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    parent = os.getppid()
    while not stop.is_set() and os.getppid() == parent:
        try:
            async with asyncio.timeout(_PARENT_POLL_SECONDS):
                await stop.wait()
        except TimeoutError:
            continue
    server.stop()


def main(argv: list[str]) -> int:
    """``python -m ai_cli.codex_thread_view SOCKET``, started by the publisher's ``attach``."""
    record, token = os.environ.get(SLOT_RECORD_ENV), os.environ.get(LAUNCH_TOKEN_ENV)
    if len(argv) != 1 or not record or not token:
        return 2
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    asyncio.run(serve(Path(argv[0]), codex_daemon.socket_path(), lambda: confirmed_thread(Path(record), token)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
