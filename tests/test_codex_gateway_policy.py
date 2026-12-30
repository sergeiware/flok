"""Admission contract at the gateway-to-engine RPC boundary."""

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from ai_cli.codex_engine_rpc import EngineRpcError
from ai_cli.codex_gateway_policy import GatewayPolicy
from ai_cli.codex_policy_fence import PolicyFence, PolicyFenceError
from ai_cli.codex_policy_readback import capture_policy_readback


def _state():
    return (
        {
            "thread": {"id": "thread-1"},
            "cwd": str(Path("/workspace").resolve()),
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandbox": {"type": "readOnly", "networkAccess": False},
            "runtimeWorkspaceRoots": [],
            "activePermissionProfile": {"id": ":read-only", "extends": None},
        },
        {
            "config": {
                "permissions": None,
                "default_permissions": None,
                "sandbox_mode": "read-only",
                "sandbox_workspace_write": None,
                "approval_policy": "on-request",
                "approvals_reviewer": "user",
            }
        },
        {},
    )


def test_given_engine_applies_settings_when_readback_matches_then_new_generation_admits_turn():
    async def exercise():
        response, config, overrides = _state()
        calls = []

        class Engine:
            async def request(self, method, params):
                calls.append((method, deepcopy(params)))
                if method == "thread/settings/update":
                    response["sandbox"] = {"type": "dangerFullAccess"}
                    response["approvalPolicy"] = "never"
                    response["activePermissionProfile"] = {"id": ":danger-full-access", "extends": None}
                    return {"id": 1, "result": {}}
                return {"id": 2, "result": {"turn": {"id": "turn-1"}}}

        async def read():
            return deepcopy(response), deepcopy(config), deepcopy(overrides)

        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        gateway = GatewayPolicy(Engine(), fence, read)
        generation, reply = await gateway.update_settings(
            0, {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"}
        )
        assert generation == 1 and reply["result"] == {}
        turn = await gateway.start_turn(1, {"threadId": "thread-1", "permissions": ":danger-full-access"})
        assert turn["result"]["turn"]["id"] == "turn-1"
        with pytest.raises(PolicyFenceError):
            await gateway.start_queued(1, {"threadId": "another-thread"})
        await gateway.start_queued(1, {"threadId": "thread-1", "queuedSubmissionId": "queued-1"})
        assert [method for method, _params in calls] == ["thread/settings/update", "turn/start", "thread/queue/start"]

    asyncio.run(exercise())


def test_given_engine_refuses_settings_when_gateway_receives_error_then_later_turn_is_blocked():
    async def exercise():
        response, config, overrides = _state()
        calls = []

        class Engine:
            async def request(self, method, params):
                calls.append(method)
                return {"id": 1, "error": {"code": -1, "message": "refused"}}

        async def read():
            return deepcopy(response), deepcopy(config), deepcopy(overrides)

        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        gateway = GatewayPolicy(Engine(), fence, read)
        with pytest.raises(EngineRpcError, match="did not acknowledge"):
            await gateway.update_settings(0, {"threadId": "thread-1", "permissions": ":danger-full-access"})
        with pytest.raises(PolicyFenceError, match="unavailable"):
            await gateway.start_turn(0, {"threadId": "thread-1"})
        assert calls == ["thread/settings/update"]

    asyncio.run(exercise())
