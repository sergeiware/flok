"""Gateway boundary: same-user observer cannot alter the owner's thread policy."""

import asyncio
import json
import os
import socket
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

import pytest
from tornado.netutil import Resolver
from tornado.websocket import websocket_connect

from ai_cli.codex_control import identity
from ai_cli.codex_engine_rpc import EngineRpc
from ai_cli.codex_gateway_dispatch import BoundGatewayDispatcher
from ai_cli.codex_gateway_ingress import GatewayIngress
from ai_cli.codex_gateway_policy import GatewayPolicy
from ai_cli.codex_policy_fence import PolicyFence
from ai_cli.codex_policy_readback import capture_policy_readback

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Codex policy gateway uses Unix domain socket peer credentials (POSIX only)",
)


@pytest.fixture
def tmp_path():
    with tempfile.TemporaryDirectory(prefix="cgw-", dir="/tmp") as td:
        yield Path(td)


async def _connect(path):
    class UnixResolver(Resolver):
        async def resolve(self, host, port, family=socket.AF_UNSPEC):
            return [(socket.AF_UNIX, str(path))]

    return await websocket_connect("ws://localhost/", resolver=UnixResolver())


def test_given_owner_and_observer_when_requests_arrive_then_only_owner_can_change_policy(tmp_path):
    async def exercise():
        response = {
            "thread": {"id": "thread-1"},
            "cwd": "/workspace",
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandbox": {"type": "readOnly", "networkAccess": False},
            "runtimeWorkspaceRoots": [],
            "activePermissionProfile": {"id": ":read-only", "extends": None},
        }
        config = {
            "config": {
                "permissions": None,
                "default_permissions": None,
                "sandbox_mode": "read-only",
                "sandbox_workspace_write": None,
                "approval_policy": "on-request",
                "approvals_reviewer": "user",
            }
        }
        calls = []

        async def engine(reader, writer):
            while raw := await reader.readline():
                message = json.loads(raw)
                method = message["method"]
                calls.append(method)
                result = {}
                if method == "thread/settings/update":
                    response["sandbox"] = {"type": "dangerFullAccess"}
                    response["approvalPolicy"] = "never"
                    response["activePermissionProfile"] = {"id": ":danger-full-access", "extends": None}
                elif method == "turn/start":
                    result = {"turn": {"id": "turn-1"}}
                elif method == "thread/queue/add":
                    result = {"queuedSubmission": {"id": "queued-1"}}
                writer.write(json.dumps({"id": message["id"], "result": result}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine, "127.0.0.1", 0)
        port = backend.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        rpc = EngineRpc(reader, writer, lambda _message: None)

        async def read():
            return deepcopy(response), deepcopy(config), {}

        fence = PolicyFence(capture_policy_readback(response, config, {}), lambda: True)
        policy = GatewayPolicy(rpc, fence, read)
        router = BoundGatewayDispatcher(rpc, policy, "thread-1", {"userAgent": "test"})
        owner_disconnected = asyncio.Event()

        def disconnect(connection):
            was_owner = connection is router._owner
            router.disconnect(connection)
            if was_owner:
                owner_disconnected.set()

        ingress = GatewayIngress(tmp_path / "gateway.sock", identity(os.getpid()), router, on_disconnect=disconnect)
        client = await _connect(tmp_path / "gateway.sock")
        child = None
        try:
            await client.write_message({"id": 1, "method": "initialize", "params": {}})
            assert json.loads(await client.read_message())["result"] == {"userAgent": "test"}
            await client.write_message({"method": "initialized"})
            script = """
import asyncio, json, socket, sys
from tornado.netutil import Resolver
from tornado.websocket import websocket_connect
class UnixResolver(Resolver):
    async def resolve(self, host, port, family=socket.AF_UNSPEC):
        return [(socket.AF_UNIX, sys.argv[1])]
async def main():
    ws = await websocket_connect('ws://localhost/', resolver=UnixResolver())
    await ws.write_message({'id': 1, 'method': 'initialize', 'params': {}})
    await ws.read_message()
    await ws.write_message({'method': 'initialized'})
    cases = [
      {'id': 2, 'method': 'thread/settings/update', 'params': {'threadId': 'thread-1', 'permissions': ':danger-full-access'}},
      {'id': 3, 'method': 'turn/start', 'params': {'threadId': 'thread-1', 'permissions': ':danger-full-access', 'input': [], 'clientUserMessageId': 'wake'}},
      {'id': 4, 'method': 'thread/queue/add', 'params': {'threadId': 'thread-1', 'input': [{'type': 'text', 'text': 'notice'}], 'clientUserMessageId': 'wake'}},
      {'id': 5, 'method': 'turn/start', 'params': {'threadId': 'thread-1', 'input': [{'type': 'text', 'text': 'notice'}], 'clientUserMessageId': 'wake'}},
    ]
    for case in cases:
        await ws.write_message(case)
        print(await ws.read_message(), flush=True)
    ws.close()
asyncio.run(main())
"""
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", script, str(tmp_path / "gateway.sock"), stdout=asyncio.subprocess.PIPE
            )
            stdout, _stderr = await asyncio.wait_for(child.communicate(), 10)
            assert child.returncode == 0
            denied_settings, denied_turn, queued, wake = [json.loads(line) for line in stdout.decode().splitlines()]
            assert denied_settings["error"]["code"] == -32001
            assert denied_turn["error"]["code"] == -32001
            assert queued["result"]["queuedSubmission"]["id"] == "queued-1"
            assert wake["result"]["turn"]["id"] == "turn-1"
            assert calls == ["thread/queue/add", "turn/start"]

            await client.write_message(
                {
                    "id": 6,
                    "method": "thread/settings/update",
                    "params": {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"},
                }
            )
            assert json.loads(await client.read_message())["result"] == {}
            await client.write_message(
                {
                    "id": 7,
                    "method": "turn/start",
                    "params": {"threadId": "thread-1", "permissions": ":danger-full-access"},
                }
            )
            assert json.loads(await client.read_message())["result"]["turn"]["id"] == "turn-1"
            assert calls == ["thread/queue/add", "turn/start", "thread/settings/update", "turn/start"]
            client.close()
            await asyncio.wait_for(owner_disconnected.wait(), 5)
            client = await _connect(tmp_path / "gateway.sock")
            await client.write_message({"id": 8, "method": "initialize", "params": {}})
            assert "result" in json.loads(await client.read_message())
            await client.write_message({"id": 9, "method": "turn/start", "params": {"threadId": "thread-1"}})
            assert json.loads(await client.read_message())["error"]["code"] == -32001
            assert calls == ["thread/queue/add", "turn/start", "thread/settings/update", "turn/start"]
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_server_approval_request_when_observer_guesses_reply_then_only_owner_can_answer(tmp_path):
    async def exercise():
        sent = []

        class Engine:
            async def send(self, message):
                sent.append(message)

        class Policy:
            def invalidate(self):
                pass

        router = BoundGatewayDispatcher(Engine(), Policy(), "thread-1", {})
        path = tmp_path / "gateway.sock"
        ingress = GatewayIngress(path, identity(os.getpid()), router, on_disconnect=router.disconnect)
        owner = await _connect(path)
        child = None
        try:
            await owner.write_message({"id": 1, "method": "initialize", "params": {}})
            assert "result" in json.loads(await owner.read_message())
            code = """
import asyncio, json, socket, sys
from tornado.netutil import Resolver
from tornado.websocket import websocket_connect
class U(Resolver):
    async def resolve(self, host, port, family=socket.AF_UNSPEC):
        return [(socket.AF_UNIX, sys.argv[1])]
async def main():
    ws=await websocket_connect('ws://localhost/', resolver=U())
    await ws.write_message({'id': 1, 'method': 'initialize', 'params': {}})
    await ws.read_message()
    print('ready', flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await ws.write_message({'id': 99, 'result': {'decision': 'accept'}})
    print(json.dumps(await ws.read_message()), flush=True)
    ws.close()
asyncio.run(main())
"""
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                code,
                str(path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            assert await asyncio.wait_for(child.stdout.readline(), 5) == b"ready\n"
            router.on_engine_message({"id": 99, "method": "item/commandExecution/requestApproval", "params": {}})
            request = json.loads(await asyncio.wait_for(owner.read_message(), 5))
            assert request["id"] == 99
            child.stdin.write(b"go\n")
            await child.stdin.drain()
            assert json.loads(await asyncio.wait_for(child.stdout.readline(), 5)) is None
            assert sent == []
            await owner.write_message({"id": 99, "result": {"decision": "accept"}})
            for _ in range(50):
                if sent:
                    break
                await asyncio.sleep(0.01)
            assert sent == [{"id": 99, "result": {"decision": "accept"}}]
            await asyncio.wait_for(child.wait(), 5)
            assert child.returncode == 0
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()
            owner.close()
            await ingress.close()

    asyncio.run(exercise())
