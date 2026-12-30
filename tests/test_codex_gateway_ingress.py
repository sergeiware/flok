"""Kernel peer identity contract for the local gateway WebSocket entry point."""

import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest
from tornado.netutil import Resolver
from tornado.websocket import websocket_connect

from ai_cli.codex_control import identity
from ai_cli.codex_gateway_ingress import GatewayIngress

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Codex policy gateway uses Unix domain socket peer credentials (POSIX only)",
)


@pytest.fixture
def tmp_path():
    with tempfile.TemporaryDirectory(prefix="cgw-", dir="/tmp") as td:
        yield Path(td)


async def _connect(path, route=""):
    class UnixResolver(Resolver):
        async def resolve(self, host, port, family=socket.AF_UNSPEC):
            return [(socket.AF_UNIX, str(path))]

    return await websocket_connect(f"ws://localhost/{route}", resolver=UnixResolver())


def test_given_owner_and_other_process_connect_when_messages_arrive_then_only_owner_is_identified(tmp_path):
    async def exercise():
        path = tmp_path / "gateway.sock"

        async def dispatch(owner, message, connection):
            await connection.write_message({"owner": owner, "value": message["value"]})

        server = GatewayIngress(path, identity(os.getpid()), dispatch)
        child = None
        try:
            for route in ("", "rpc"):
                client = await _connect(path, route)
                try:
                    await client.write_message({"value": "owner"})
                    assert json.loads(await asyncio.wait_for(client.read_message(), 5)) == {
                        "owner": True,
                        "value": "owner",
                    }
                finally:
                    client.close()

            code = """
import asyncio, json, socket, sys
from tornado.netutil import Resolver
from tornado.websocket import websocket_connect
class UnixResolver(Resolver):
    async def resolve(self, host, port, family=socket.AF_UNSPEC):
        return [(socket.AF_UNIX, sys.argv[1])]
async def main():
    ws = await websocket_connect('ws://localhost/', resolver=UnixResolver())
    await ws.write_message({'value': 'observer'})
    print(await ws.read_message(), flush=True)
    ws.close()
asyncio.run(main())
"""
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code, str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await asyncio.wait_for(child.communicate(), 10)
            assert child.returncode == 0, stderr.decode()
            assert json.loads(stdout) == {"owner": False, "value": "observer"}
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()
            await server.close()
        assert not path.exists()

    asyncio.run(exercise())


def test_given_existing_socket_when_gateway_binds_then_it_is_not_removed(tmp_path):
    path = tmp_path / "gateway.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as existing:
        existing.bind(str(path))
        before = path.stat().st_ino

        async def dispatch(_owner, _message, _connection):
            raise AssertionError("unexpected dispatch")

        with pytest.raises(OSError):
            GatewayIngress(path, identity(os.getpid()), dispatch)
        assert path.stat().st_ino == before


def test_given_duplicate_json_keys_when_received_then_dispatch_is_not_called(tmp_path):
    async def exercise():
        path = tmp_path / "gateway.sock"
        calls = []

        async def dispatch(owner, message, connection):
            calls.append((owner, message, connection))
            await connection.write_message({"accepted": True})

        server = GatewayIngress(path, identity(os.getpid()), dispatch)
        try:
            client = await _connect(path)
            try:
                await client.write_message('{"method":"read"}')
                assert json.loads(await asyncio.wait_for(client.read_message(), 5)) == {"accepted": True}
                await client.write_message('{"method":"read","method":"write"}')
                assert await asyncio.wait_for(client.read_message(), 5) is None
                assert client.close_code == 1008
                assert len(calls) == 1
            finally:
                client.close()
        finally:
            await server.close()

    asyncio.run(exercise())


def test_given_owner_exits_after_observer_connects_when_message_arrives_then_it_is_rejected(tmp_path):
    async def exercise():
        path = tmp_path / "gateway.sock"
        calls = []
        owner = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(30)")
        server = None
        client = None
        try:

            async def dispatch(is_owner, message, connection):
                calls.append((is_owner, message, connection))

            server = GatewayIngress(path, identity(owner.pid), dispatch)
            client = await _connect(path)
            owner.terminate()
            await asyncio.wait_for(owner.wait(), 5)
            await client.write_message('{"method":"read"}')
            assert await asyncio.wait_for(client.read_message(), 5) is None
            assert client.close_code == 1008
            assert calls == []
        finally:
            if client is not None:
                client.close()
            if owner.returncode is None:
                owner.kill()
                await owner.wait()
            if server is not None:
                await server.close()

    asyncio.run(exercise())


def test_given_socket_path_is_replaced_when_gateway_closes_then_replacement_is_preserved(tmp_path):
    async def exercise():
        path = tmp_path / "gateway.sock"

        async def dispatch(_owner, _message, _connection):
            raise AssertionError("unexpected dispatch")

        server = GatewayIngress(path, identity(os.getpid()), dispatch)
        path.unlink()
        path.write_text("replacement", encoding="utf-8")
        await server.close()
        assert path.read_text(encoding="utf-8") == "replacement"

    asyncio.run(exercise())


def test_given_owner_dies_after_message_check_when_dispatch_runs_then_request_is_rejected(tmp_path, monkeypatch):
    async def exercise():
        calls = []
        checks = 0

        def live_until_dispatch(_owner):
            nonlocal checks
            checks += 1
            return checks < 4

        async def dispatch(*args):
            calls.append(args)

        monkeypatch.setattr("ai_cli.codex_gateway_ingress.live", live_until_dispatch)
        server = GatewayIngress(tmp_path / "gateway.sock", identity(os.getpid()), dispatch)
        try:
            client = await _connect(tmp_path / "gateway.sock")
            try:
                await client.write_message('{"method":"read"}')
                assert await asyncio.wait_for(client.read_message(), 5) is None
                assert client.close_code == 1008
                assert calls == []
            finally:
                client.close()
        finally:
            await server.close()

    asyncio.run(exercise())


def test_given_client_disconnects_during_dispatch_when_connection_closes_then_dispatch_is_cancelled(tmp_path):
    async def exercise():
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def dispatch(_owner, _message, _connection):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        path = tmp_path / "gateway.sock"
        server = GatewayIngress(path, identity(os.getpid()), dispatch)
        try:
            client = await _connect(path)
            await client.write_message('{"method":"test"}')
            await asyncio.wait_for(started.wait(), 5)
            client.close()
            await asyncio.wait_for(cancelled.wait(), 5)
        finally:
            await server.close()

    asyncio.run(exercise())


def test_given_open_websocket_when_gateway_stops_then_connection_and_dispatch_are_closed(tmp_path):
    async def exercise():
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def dispatch(_owner, _message, _connection):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        path = tmp_path / "gateway.sock"
        server = GatewayIngress(path, identity(os.getpid()), dispatch)
        client = await _connect(path)
        try:
            await client.write_message('{"method":"test"}')
            await asyncio.wait_for(started.wait(), 5)
            await server.close()
            await asyncio.wait_for(cancelled.wait(), 5)
            assert await asyncio.wait_for(client.read_message(), 5) is None
            assert not path.exists()
        finally:
            client.close()
            await server.close()

    asyncio.run(exercise())
