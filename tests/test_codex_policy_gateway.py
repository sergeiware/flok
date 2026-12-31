"""Unit tests for PolicyGatewaySession enforcement, thread switching, and diagnostics."""

from __future__ import annotations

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
from ai_cli.codex_gateway_ingress import GatewayIngress
from ai_cli.codex_policy_gateway import LaunchPolicy, PolicyGatewaySession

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


def _base_config(sandbox_mode: str = "workspace-write") -> dict:
    return {
        "config": {
            "permissions": None,
            "default_permissions": None,
            "sandbox_mode": sandbox_mode,
            "sandbox_workspace_write": {
                "writable_roots": ["/allowed"],
                "network_access": False,
                "exclude_tmpdir_env_var": True,
                "exclude_slash_tmp": True,
            },
            "approval_policy": "on-request",
            "approvals_reviewer": "user",
        }
    }


def _thread_result(tid: str, sandbox: dict, approval: str = "on-request") -> dict:
    return {
        "thread": {"id": tid},
        "cwd": "/workspace",
        "approvalPolicy": approval,
        "approvalsReviewer": "user",
        "sandbox": deepcopy(sandbox),
        "runtimeWorkspaceRoots": [],
        "activePermissionProfile": None,
    }


def test_given_owner_daily_commands_and_thread_switch_when_routed_then_allowed_and_rebound(tmp_path):
    async def exercise():
        ws_sandbox = {
            "type": "workspaceWrite",
            "writableRoots": ["/allowed"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        }
        seen_calls: list[tuple[str, dict]] = []
        current_threads = {
            "t1": _thread_result("t1", ws_sandbox),
            "t2": _thread_result("t2", {"type": "dangerFullAccess"}, approval="never"),
        }

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                seen_calls.append((method, params))
                if method == "config/read":
                    res = _base_config()
                elif method == "thread/start":
                    tid = "t2" if any(m == "thread/start" for m, _ in seen_calls[:-1]) else "t1"
                    res = deepcopy(current_threads[tid])
                elif method == "thread/resume":
                    assert params.get("excludeTurns") is True or params.get("threadId") == "t2"
                    res = deepcopy(current_threads[params["threadId"]])
                elif method == "thread/settings/update":
                    tid = params["threadId"]
                    if "sandboxPolicy" in params:
                        current_threads[tid]["sandbox"] = deepcopy(params["sandboxPolicy"])
                    if "approvalPolicy" in params:
                        current_threads[tid]["approvalPolicy"] = params["approvalPolicy"]
                    res = {}
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        policy = LaunchPolicy(
            sandbox_mode="workspace-write",
            approval_policy="on-request",
            writable_roots=("/allowed",),
            network_access=False,
            exclude_tmpdir_env_var=True,
            exclude_slash_tmp=True,
        )
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:

            async def call(rid: int, method: str, params: dict):
                await client.write_message({"id": rid, "method": method, "params": params})
                return json.loads(await asyncio.wait_for(client.read_message(), 5))

            assert (await call(1, "initialize", {}))["result"] == {"userAgent": "test"}
            await client.write_message({"method": "initialized"})
            opened = await call(2, "thread/start", {})
            assert opened["result"]["thread"]["id"] == "t1"

            for rid, (method, params) in enumerate(
                [
                    ("thread/compact/start", {"threadId": "t1"}),
                    ("review/start", {"threadId": "t1", "target": "uncommitted"}),
                    ("thread/shellCommand", {"threadId": "t1", "command": "echo hi"}),
                    ("thread/goal/set", {"threadId": "t1", "objective": "test"}),
                    ("thread/goal/get", {"threadId": "t1"}),
                    ("thread/goal/clear", {"threadId": "t1"}),
                    ("thread/backgroundTerminals/clean", {"threadId": "t1"}),
                    ("account/usage/read", {}),
                    (
                        "mcpServer/resource/read",
                        {"threadId": "t1", "server": "status", "uri": "ui://status/footer", "_meta": {"state": {}}},
                    ),
                ],
                start=3,
            ):
                reply = await call(rid, method, params)
                assert "error" not in reply, (method, reply)

            foreign_read = {"threadId": "other", "server": "status", "uri": "ui://status/footer"}
            assert (await call(19, "mcpServer/resource/read", foreign_read))["error"]["code"] == -32001

            switched = await call(20, "thread/start", {})
            assert "error" not in switched, switched
            assert switched["result"]["thread"]["id"] == "t2"
            assert switched["result"]["sandbox"] == ws_sandbox
            assert switched["result"]["approvalPolicy"] == "on-request"
            assert any(m == "thread/resume" and p.get("excludeTurns") is True for m, p in seen_calls)
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_unverified_policy_after_update_when_opening_thread_then_refuses(tmp_path):
    async def exercise():
        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                if method == "config/read":
                    res = _base_config()
                elif method in {"thread/start", "thread/resume"}:
                    res = _thread_result("t1", {"type": "dangerFullAccess"}, approval="never")
                elif method == "thread/settings/update":
                    res = {}
                else:
                    res = {}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        policy = LaunchPolicy(sandbox_mode="read-only")
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:
            await client.write_message({"id": 1, "method": "initialize", "params": {}})
            await client.read_message()
            await client.write_message({"method": "initialized"})
            await client.write_message({"id": 2, "method": "thread/resume", "params": {"threadId": "t1"}})
            reply = json.loads(await asyncio.wait_for(client.read_message(), 5))
            assert "error" in reply
            assert "does not match launch policy" in reply["error"]["message"]
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_auxiliary_readonly_thread_when_turn_mutates_policy_then_refused(tmp_path):
    async def exercise():
        ro = {"type": "readOnly", "networkAccess": False}

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "config/read":
                    res = _base_config("read-only")
                elif method == "thread/start":
                    if params.get("permissions") == ":read-only":
                        res = _thread_result("aux-1", ro, approval="never")
                    else:
                        res = _thread_result("main-1", ro, approval="on-request")
                elif method == "thread/resume":
                    res = _thread_result("main-1", ro, approval="on-request")
                else:
                    res = {"turn": {"id": "turn-1"}}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        session = PolicyGatewaySession(
            rpc, identity(os.getpid()), LaunchPolicy(sandbox_mode="read-only"), {"userAgent": "t"}
        )
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:

            async def call(rid: int, method: str, params: dict):
                await client.write_message({"id": rid, "method": method, "params": params})
                return json.loads(await asyncio.wait_for(client.read_message(), 5))

            await call(1, "initialize", {})
            await client.write_message({"method": "initialized"})
            assert (await call(2, "thread/start", {}))["result"]["thread"]["id"] == "main-1"
            aux = await call(3, "thread/start", {"permissions": ":read-only"})
            assert aux["result"]["thread"]["id"] == "aux-1"
            ok_turn = await call(4, "turn/start", {"threadId": "aux-1", "input": []})
            assert "error" not in ok_turn
            bad_turn = await call(
                5,
                "turn/start",
                {"threadId": "aux-1", "sandboxPolicy": {"type": "dangerFullAccess"}, "input": []},
            )
            assert "error" in bad_turn
            bad_cwd = await call(6, "turn/start", {"threadId": "aux-1", "cwd": "/other", "input": []})
            assert "error" in bad_cwd
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_poisoned_fence_when_later_turn_arrives_then_returns_clear_restart_message(tmp_path):
    async def exercise():
        ro = {"type": "readOnly", "networkAccess": False}
        drift = {"changed": False}

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                if method == "config/read":
                    res = _base_config("read-only")
                elif method == "thread/start":
                    res = _thread_result("main-1", ro)
                elif method == "thread/resume":
                    sb = {"type": "dangerFullAccess"} if drift["changed"] else ro
                    res = _thread_result("main-1", sb)
                else:
                    res = {"turn": {"id": "turn-1"}}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        session = PolicyGatewaySession(
            rpc, identity(os.getpid()), LaunchPolicy(sandbox_mode="read-only"), {"userAgent": "t"}
        )
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:

            async def call(rid: int, method: str, params: dict):
                await client.write_message({"id": rid, "method": method, "params": params})
                return json.loads(await asyncio.wait_for(client.read_message(), 5))

            await call(1, "initialize", {})
            await client.write_message({"method": "initialized"})
            await call(2, "thread/start", {})
            drift["changed"] = True
            first = await call(3, "turn/start", {"threadId": "main-1", "input": []})
            second = await call(4, "turn/start", {"threadId": "main-1", "input": []})
            assert "permission policy changed since launch" in first["error"]["message"]
            assert "restart this session" in second["error"]["message"]
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_cwd_dedup_and_thread_visualization_root_when_matching_sandbox_then_allows_only_expected_roots(
    tmp_path, monkeypatch
):
    from ai_cli.codex_policy_gateway import _sandbox_matches

    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    viz_dir = str(codex_home / "visualizations" / "2026" / "12" / "07" / "thread-123")
    desired = {
        "type": "workspaceWrite",
        "writableRoots": ["/workspace", "/allowed"],
        "networkAccess": True,
        "excludeTmpdirEnvVar": True,
        "excludeSlashTmp": True,
    }
    actual_with_viz_and_dedup = {
        "type": "workspaceWrite",
        "writableRoots": [viz_dir, "/allowed"],
        "networkAccess": True,
        "excludeTmpdirEnvVar": True,
        "excludeSlashTmp": True,
    }
    assert _sandbox_matches(actual_with_viz_and_dedup, desired, "/workspace", "thread-123")

    wrong_thread_viz = str(codex_home / "visualizations" / "2026" / "12" / "07" / "other-thread")
    assert not _sandbox_matches(
        {**desired, "writableRoots": [wrong_thread_viz, "/allowed"]},
        desired,
        "/workspace",
        "thread-123",
    )
    assert not _sandbox_matches(
        {**desired, "writableRoots": ["/unexpected", "/allowed"]},
        desired,
        "/workspace",
        "thread-123",
    )


def test_given_late_observer_and_reconnecting_owner_when_threads_switch_then_clients_survive(tmp_path):
    async def exercise():
        ws_sandbox = {
            "type": "workspaceWrite",
            "writableRoots": ["/allowed"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        }
        threads: dict[str, dict] = {}
        counter = [0]

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "config/read":
                    res = _base_config()
                elif method in {"thread/start", "thread/fork"}:
                    counter[0] += 1
                    tid = f"t{counter[0]}"
                    threads[tid] = _thread_result(tid, ws_sandbox)
                    res = deepcopy(threads[tid])
                elif method == "thread/resume":
                    res = deepcopy(threads[params["threadId"]])
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        policy = LaunchPolicy(
            sandbox_mode="workspace-write",
            approval_policy="on-request",
            writable_roots=("/allowed",),
            network_access=False,
            exclude_tmpdir_env_var=True,
            exclude_slash_tmp=True,
        )
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})

        class FakeConn:
            def __init__(self):
                self.out: list[dict] = []
                self.closed = None

            async def write_message(self, message):
                self.out.append(message)

            def close(self, code=None, reason=None):
                self.closed = (code, reason)

        async def call(conn, owner, rid, method, params):
            start = len(conn.out)
            await session(owner, {"id": rid, "method": method, "params": params}, conn)
            assert conn.closed is None, conn.closed
            return conn.out[start:][-1]

        owner1 = FakeConn()
        observer = FakeConn()
        try:
            assert "result" in await call(owner1, True, 1, "initialize", {})
            assert "result" in await call(owner1, True, 2, "thread/start", {})
            assert "result" in await call(observer, False, 1, "initialize", {})
            assert "result" in await call(observer, False, 2, "thread/read", {"threadId": "t1"})
            assert "result" in await call(owner1, True, 3, "thread/start", {})
            assert "result" in await call(observer, False, 3, "thread/read", {"threadId": "t2"})
            assert "result" in await call(
                observer,
                False,
                4,
                "turn/start",
                {"threadId": "t2", "input": [], "clientUserMessageId": "wake-1"},
            )

            session.disconnect(owner1)
            owner2 = FakeConn()
            assert "result" in await call(owner2, True, 1, "initialize", {})
            assert "result" in await call(owner2, True, 2, "thread/resume", {"threadId": "t1"})
            assert "result" in await call(owner2, True, 3, "turn/start", {"threadId": "t1", "input": []})
        finally:
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_forked_thread_and_pending_approval_when_returning_to_main_then_both_work(tmp_path):
    async def exercise():
        ws_sandbox = {
            "type": "workspaceWrite",
            "writableRoots": ["/allowed"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        }
        threads: dict[str, dict] = {}
        counter = [0]
        seen_responses: list[dict] = []

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                if "method" not in msg:
                    seen_responses.append(msg)
                    continue
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "config/read":
                    res = _base_config()
                elif method in {"thread/start", "thread/fork"}:
                    counter[0] += 1
                    tid = f"t{counter[0]}"
                    threads[tid] = _thread_result(tid, ws_sandbox)
                    res = deepcopy(threads[tid])
                elif method == "thread/resume":
                    res = deepcopy(threads[params["threadId"]])
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        session_holder: list[PolicyGatewaySession] = []
        rpc = EngineRpc(reader, writer, lambda m: session_holder[0].on_engine_message(m) if session_holder else None)
        policy = LaunchPolicy(
            sandbox_mode="workspace-write",
            approval_policy="on-request",
            writable_roots=("/allowed",),
            network_access=False,
            exclude_tmpdir_env_var=True,
            exclude_slash_tmp=True,
        )
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})
        session_holder.append(session)
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:

            async def call(rid: int, method: str, params: dict):
                await client.write_message({"id": rid, "method": method, "params": params})
                return json.loads(await asyncio.wait_for(client.read_message(), 5))

            await call(1, "initialize", {})
            await client.write_message({"method": "initialized"})
            assert (await call(2, "thread/start", {}))["result"]["thread"]["id"] == "t1"
            session.on_engine_message(
                {
                    "id": "srv-approval-1",
                    "method": "item/commandExecution/requestApproval",
                    "params": {"threadId": "t1"},
                }
            )
            approval_msg = json.loads(await asyncio.wait_for(client.read_message(), 5))
            assert approval_msg["id"] == "srv-approval-1"

            forked = await call(3, "thread/fork", {"threadId": "t1", "ephemeral": True})
            assert forked["result"]["thread"]["id"] == "t2"

            await client.write_message({"id": "srv-approval-1", "result": {"decision": "accept"}})
            back_on_t1 = await call(4, "turn/start", {"threadId": "t1", "input": []})
            assert "error" not in back_on_t1, back_on_t1
            turn_on_t2 = await call(5, "turn/start", {"threadId": "t2", "input": []})
            assert "error" not in turn_on_t2, turn_on_t2
            assert any(
                m.get("id") == "srv-approval-1" and m.get("result") == {"decision": "accept"} for m in seen_responses
            )
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_owner_sandbox_update_with_server_viz_root_when_followed_by_turn_then_succeeds(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    viz_root = str(codex_home / "visualizations" / "2026" / "12" / "26" / "t1")

    async def exercise():
        ws_sandbox = {
            "type": "workspaceWrite",
            "writableRoots": ["/allowed"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        }
        state = {"t1": _thread_result("t1", ws_sandbox)}

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "config/read":
                    res = _base_config()
                elif method in {"thread/start", "thread/resume"}:
                    res = deepcopy(state["t1"])
                elif method == "thread/settings/update":
                    sb = deepcopy(params["sandboxPolicy"])
                    sb["writableRoots"] = [viz_root, *sb["writableRoots"]]
                    state["t1"]["sandbox"] = sb
                    res = {}
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        policy = LaunchPolicy(
            sandbox_mode="workspace-write",
            approval_policy="on-request",
            writable_roots=("/allowed",),
            network_access=False,
            exclude_tmpdir_env_var=True,
            exclude_slash_tmp=True,
        )
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:

            async def call(rid: int, method: str, params: dict):
                await client.write_message({"id": rid, "method": method, "params": params})
                return json.loads(await asyncio.wait_for(client.read_message(), 5))

            await call(1, "initialize", {})
            await client.write_message({"method": "initialized"})
            await call(2, "thread/start", {})
            updated = await call(
                3,
                "thread/settings/update",
                {"threadId": "t1", "sandboxPolicy": {**ws_sandbox, "networkAccess": True}},
            )
            assert "error" not in updated, updated
            later = await call(4, "turn/start", {"threadId": "t1", "input": []})
            assert "error" not in later, later
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_turn_or_settings_or_aux_with_mismatched_environments_then_refused(tmp_path):
    async def exercise():
        ro = {"type": "readOnly", "networkAccess": False}

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "config/read":
                    res = _base_config("read-only")
                elif method == "thread/start":
                    tid = "aux-1" if params.get("permissions") == ":read-only" else "main-1"
                    res = _thread_result(tid, ro)
                elif method == "thread/resume":
                    res = _thread_result("main-1", ro)
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        session = PolicyGatewaySession(
            rpc, identity(os.getpid()), LaunchPolicy(sandbox_mode="read-only"), {"userAgent": "test"}
        )
        sock_dir = tmp_path / "gw"
        sock_dir.mkdir(mode=0o700)
        sock = sock_dir / "gw.sock"
        ingress = GatewayIngress(sock, identity(os.getpid()), session, on_disconnect=session.disconnect)
        client = await _connect(sock)
        try:

            async def call(rid: int, method: str, params: dict):
                await client.write_message({"id": rid, "method": method, "params": params})
                return json.loads(await asyncio.wait_for(client.read_message(), 5))

            await call(1, "initialize", {})
            await client.write_message({"method": "initialized"})
            await call(2, "thread/start", {})
            await call(3, "thread/start", {"permissions": ":read-only"})

            bad_env = [{"environmentId": "local", "cwd": "/", "runtimeWorkspaceRoots": ["/"]}]
            good_env = [{"environmentId": "local", "cwd": "/workspace", "runtimeWorkspaceRoots": []}]
            assert "error" in await call(4, "turn/start", {"threadId": "main-1", "input": [], "environments": bad_env})
            assert "error" in await call(5, "thread/settings/update", {"threadId": "main-1", "environments": bad_env})
            assert "error" in await call(6, "turn/start", {"threadId": "aux-1", "input": [], "environments": good_env})
            ok_turn = await call(7, "turn/start", {"threadId": "main-1", "input": [], "environments": good_env})
            assert "error" not in ok_turn, ok_turn
        finally:
            client.close()
            await ingress.close()
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_owner_tightens_or_widens_thread_when_fork_resume_or_reconnect_runs_then_policy_persists():
    async def exercise():
        ws_sandbox = {
            "type": "workspaceWrite",
            "writableRoots": ["/allowed"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        }
        ro_sandbox = {"type": "readOnly", "networkAccess": False}
        dfa_sandbox = {"type": "dangerFullAccess"}
        threads: dict[str, dict] = {}
        seen: list[tuple[str, dict]] = []
        counter = [0]

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                seen.append((method, deepcopy(params)))
                if method == "config/read":
                    res = _base_config()
                elif method in {"thread/start", "thread/fork"}:
                    counter[0] += 1
                    tid = f"t{counter[0]}"
                    threads[tid] = _thread_result(tid, ws_sandbox, approval="on-request")
                    res = deepcopy(threads[tid])
                elif method == "thread/resume":
                    res = deepcopy(threads[params["threadId"]])
                elif method == "thread/settings/update":
                    tid = params["threadId"]
                    if "sandboxPolicy" in params:
                        threads[tid]["sandbox"] = deepcopy(params["sandboxPolicy"])
                    if "approvalPolicy" in params:
                        threads[tid]["approvalPolicy"] = params["approvalPolicy"]
                    res = {}
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        policy = LaunchPolicy(
            sandbox_mode="workspace-write",
            approval_policy="on-request",
            writable_roots=("/allowed",),
            network_access=False,
            exclude_tmpdir_env_var=True,
            exclude_slash_tmp=True,
        )
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})

        class FakeConn:
            def __init__(self):
                self.out: list[dict] = []
                self.closed = None

            async def write_message(self, message):
                self.out.append(message)

            def close(self, code=None, reason=None):
                self.closed = (code, reason)

        async def call(conn, rid, method, params):
            start = len(conn.out)
            await session(True, {"id": rid, "method": method, "params": params}, conn)
            assert conn.closed is None, conn.closed
            return conn.out[start:][-1]

        owner = FakeConn()
        try:
            assert "result" in await call(owner, 1, "initialize", {})
            assert (await call(owner, 2, "thread/start", {}))["result"]["thread"]["id"] == "t1"

            upd = await call(
                owner,
                3,
                "thread/settings/update",
                {"threadId": "t1", "sandboxPolicy": ro_sandbox, "approvalPolicy": "untrusted"},
            )
            assert "error" not in upd, upd

            forked = await call(owner, 4, "thread/fork", {"threadId": "t1", "sandbox": "read-only"})
            assert "error" not in forked, forked
            assert forked["result"]["sandbox"] == ro_sandbox
            assert forked["result"]["approvalPolicy"] == "untrusted"
            assert [p.get("sandbox") for m, p in seen if m == "thread/fork"][-1] == "read-only"
            assert "error" not in await call(owner, 5, "turn/start", {"threadId": "t2", "input": []})

            resumed = await call(owner, 6, "thread/resume", {"threadId": "t1", "sandbox": "read-only"})
            assert "error" not in resumed, resumed
            assert resumed["result"]["sandbox"] == ro_sandbox
            assert resumed["result"]["approvalPolicy"] == "untrusted"

            session.disconnect(owner)
            owner2 = FakeConn()
            assert "result" in await call(owner2, 1, "initialize", {})
            resumed2 = await call(owner2, 2, "thread/resume", {"threadId": "t1"})
            assert "error" not in resumed2, resumed2
            assert resumed2["result"]["sandbox"] == ro_sandbox
            assert resumed2["result"]["approvalPolicy"] == "untrusted"
            assert "error" not in await call(owner2, 3, "turn/start", {"threadId": "t1", "input": []})

            widened = await call(
                owner2,
                4,
                "thread/settings/update",
                {"threadId": "t1", "sandboxPolicy": dfa_sandbox, "approvalPolicy": "never"},
            )
            assert "error" not in widened, widened
            forked_wide = await call(owner2, 5, "thread/fork", {"threadId": "t1"})
            assert "error" not in forked_wide, forked_wide
            assert forked_wide["result"]["sandbox"] == dfa_sandbox
            assert forked_wide["result"]["approvalPolicy"] == "never"
        finally:
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())


def test_given_unsubscribed_thread_when_resumed_or_forked_then_remembered_policy_persists():
    async def exercise():
        ws_sandbox = {
            "type": "workspaceWrite",
            "writableRoots": ["/allowed"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        }
        ro_sandbox = {"type": "readOnly", "networkAccess": False}
        threads: dict[str, dict] = {
            "unseen": _thread_result("unseen", {"type": "dangerFullAccess"}, approval="never"),
        }
        counter = [0]

        async def engine_server(reader, writer):
            while raw := await reader.readline():
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                if method == "config/read":
                    res = _base_config()
                elif method in {"thread/start", "thread/fork"}:
                    counter[0] += 1
                    tid = f"t{counter[0]}"
                    threads[tid] = _thread_result(tid, ws_sandbox, approval="on-request")
                    res = deepcopy(threads[tid])
                elif method == "thread/resume":
                    res = deepcopy(threads[params["threadId"]])
                elif method == "thread/settings/update":
                    tid = params["threadId"]
                    if "sandboxPolicy" in params:
                        threads[tid]["sandbox"] = deepcopy(params["sandboxPolicy"])
                    if "approvalPolicy" in params:
                        threads[tid]["approvalPolicy"] = params["approvalPolicy"]
                    res = {}
                else:
                    res = {"ok": method}
                writer.write(json.dumps({"id": msg["id"], "result": res}).encode() + b"\n")
                await writer.drain()
            writer.close()
            await writer.wait_closed()

        backend = await asyncio.start_server(engine_server, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", backend.sockets[0].getsockname()[1])
        rpc = EngineRpc(reader, writer, lambda _m: None)
        policy = LaunchPolicy(
            sandbox_mode="workspace-write",
            approval_policy="on-request",
            writable_roots=("/allowed",),
            network_access=False,
            exclude_tmpdir_env_var=True,
            exclude_slash_tmp=True,
        )
        session = PolicyGatewaySession(rpc, identity(os.getpid()), policy, {"userAgent": "test"})

        class FakeConn:
            def __init__(self):
                self.out: list[dict] = []
                self.closed = None

            async def write_message(self, message):
                self.out.append(message)

            def close(self, code=None, reason=None):
                self.closed = (code, reason)

        async def call(conn, rid, method, params):
            start = len(conn.out)
            await session(True, {"id": rid, "method": method, "params": params}, conn)
            assert conn.closed is None, conn.closed
            return conn.out[start:][-1]

        owner = FakeConn()
        try:
            assert "result" in await call(owner, 1, "initialize", {})
            assert (await call(owner, 2, "thread/start", {}))["result"]["thread"]["id"] == "t1"
            assert "error" not in await call(
                owner,
                3,
                "thread/settings/update",
                {"threadId": "t1", "sandboxPolicy": ro_sandbox, "approvalPolicy": "untrusted"},
            )
            assert "error" not in await call(owner, 4, "thread/unsubscribe", {"threadId": "t1"})
            assert "error" not in await call(owner, 5, "thread/start", {})

            resumed = await call(owner, 6, "thread/resume", {"threadId": "t1", "sandbox": "read-only"})
            assert "error" not in resumed, resumed
            assert resumed["result"]["sandbox"] == ro_sandbox
            assert resumed["result"]["approvalPolicy"] == "untrusted"

            assert "error" not in await call(owner, 7, "thread/unsubscribe", {"threadId": "t1"})
            forked = await call(owner, 8, "thread/fork", {"threadId": "t1", "sandbox": "read-only"})
            assert "error" not in forked, forked
            assert forked["result"]["sandbox"] == ro_sandbox
            assert forked["result"]["approvalPolicy"] == "untrusted"

            unseen = await call(owner, 9, "thread/resume", {"threadId": "unseen"})
            assert "error" not in unseen, unseen
            assert unseen["result"]["sandbox"] == ws_sandbox
            assert unseen["result"]["approvalPolicy"] == "on-request"
        finally:
            await rpc.close()
            backend.close()
            await backend.wait_closed()

    asyncio.run(exercise())
