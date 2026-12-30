"""Unix WebSocket ingress for a private Codex policy gateway.

This module authenticates peer processes via kernel credentials and is wired into
session launch through :mod:`ai_cli.codex_policy_gateway` and
:mod:`ai_cli.codex_publisher`. Authorization of individual RPC methods belongs to
the dispatcher, which distinguishes the owner TUI from same-user observers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import stat
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
from tornado.httpserver import HTTPServer
from tornado.web import Application
from tornado.websocket import WebSocketHandler

from .codex_control import _peer, identity, live

Dispatch = Callable[[bool, dict[str, Any], "GatewaySocket"], Awaitable[None]]


@dataclass
class _IngressState:
    closing: bool = False
    connections: set[GatewaySocket] = field(default_factory=set)
    on_disconnect: Callable[[GatewaySocket], None] | None = None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise ValueError("invalid JSON constant")


class GatewaySocket(WebSocketHandler):
    """Authenticate the Unix peer before every message is dispatched."""

    def initialize(self, owner: dict[str, Any], dispatch: Dispatch, state: _IngressState) -> None:
        self._owner = owner
        self._dispatch = dispatch
        self._state = state
        self._peer_pid: int | None = None
        self._peer_uid: int | None = None
        self._inflight: set[asyncio.Task[Any]] = set()

    def check_origin(self, origin: str) -> bool:
        return False

    def open(self) -> None:
        try:
            ws_conn = self.ws_connection
            stream = getattr(ws_conn, "stream", None)
            connection = getattr(stream, "socket", None)
            if connection is None:
                raise ValueError("peer socket unavailable")
            self._peer_pid, self._peer_uid = _peer(connection)
            if self._state.closing or self._peer_uid != os.geteuid() or not live(self._owner):
                raise ValueError("unproved peer or owner")
            self._state.connections.add(self)
        except (AttributeError, OSError, ValueError, struct.error):
            self.close(code=1008, reason="peer identity unavailable")

    def on_message(self, raw: str | bytes) -> None:
        try:
            if self._state.closing or not isinstance(raw, str) or not live(self._owner):
                raise ValueError("owner unavailable")
            if self._peer_uid != os.geteuid() or self._peer_pid is None:
                raise ValueError("peer unavailable")
            owner = self._peer_pid == self._owner.get("pid")
            if owner and identity(self._peer_pid) != self._owner:
                raise ValueError("owner identity changed")
            message = json.loads(raw, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
            if not isinstance(message, dict):
                raise ValueError("invalid message")
        except (OSError, ValueError, TypeError, psutil.Error):
            self.close(code=1008, reason="invalid peer or message")
            return
        task = asyncio.create_task(self._run_dispatch(owner, message))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def _run_dispatch(self, owner: bool, message: dict[str, Any]) -> None:
        try:
            if self._state.closing or not live(self._owner):
                self.close(code=1008, reason="owner unavailable")
                return
            if owner and (self._peer_pid is None or identity(self._peer_pid) != self._owner):
                self.close(code=1008, reason="owner identity changed")
                return
            await self._dispatch(owner, message, self)
        except Exception:
            self.close(code=1011, reason="gateway unavailable")

    def on_close(self) -> None:
        self._state.connections.discard(self)
        for task in tuple(self._inflight):
            task.cancel()
        if self._state.on_disconnect is not None:
            self._state.on_disconnect(self)

    def shutdown(self) -> None:
        for task in tuple(self._inflight):
            task.cancel()
        self.close(code=1001, reason="gateway stopping")


class GatewayIngress:
    """Bind one unused private socket and preserve an existing socket on refusal."""

    def __init__(
        self,
        path: Path,
        owner: dict[str, Any],
        dispatch: Dispatch,
        *,
        on_disconnect: Callable[[GatewaySocket], None] | None = None,
    ) -> None:
        self._path = path
        parent = path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
            raise ValueError("gateway socket directory is not private")
        if not live(owner):
            raise ValueError("gateway owner is not live")
        self._state = _IngressState(on_disconnect=on_disconnect)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket_identity: tuple[int, int] | None = None
        try:
            listener.setblocking(False)
            listener.bind(str(path))
            info = path.lstat()
            self._socket_identity = (info.st_dev, info.st_ino)
            path.chmod(0o600)
            listener.listen(socket.SOMAXCONN)
            app = Application(
                [
                    (
                        r"/(?:rpc)?",
                        GatewaySocket,
                        {"owner": dict(owner), "dispatch": dispatch, "state": self._state},
                    )
                ],
                websocket_max_message_size=2**63 - 1,
            )
            self._server = HTTPServer(app)
            self._server.add_socket(listener)
        except BaseException:
            listener.close()
            with contextlib.suppress(OSError):
                self._unlink_owned()
            raise

    def _unlink_owned(self) -> None:
        try:
            info = self._path.lstat()
            if (info.st_dev, info.st_ino) == self._socket_identity and stat.S_ISSOCK(info.st_mode):
                self._path.unlink()
        except FileNotFoundError:
            pass

    async def close(self) -> None:
        self._state.closing = True
        self._server.stop()
        for connection in tuple(self._state.connections):
            connection.shutdown()
        await self._server.close_all_connections()
        with contextlib.suppress(OSError):
            self._unlink_owned()
