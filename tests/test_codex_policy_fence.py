"""Security contract: an admitted turn cannot race a policy transition.

These focused tests cover concurrency and uncertainty in the admission primitive;
they do not replace a real engine, transport, or process-identity integration test.
"""

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from ai_cli.codex_policy_fence import PolicyFence, PolicyFenceError
from ai_cli.codex_policy_readback import capture_policy_readback


@pytest.fixture
def policy_state():
    response = {
        "thread": {"id": "thread-1"},
        "cwd": str(Path("/workspace").resolve()),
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
    return response, config, {}


def test_given_concurrent_settings_and_turn_when_policy_changes_then_old_generation_cannot_submit(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        started, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def read():
            return deepcopy(response), deepcopy(config), deepcopy(overrides)

        async def apply(_request):
            started.set()
            await release.wait()
            response["sandbox"] = {"type": "dangerFullAccess"}
            response["approvalPolicy"] = "never"
            response["activePermissionProfile"] = {"id": ":danger-full-access", "extends": None}

        async def submit(params):
            sent.append(params)

        update = asyncio.create_task(
            fence.owner_settings(
                0,
                {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"},
                read,
                apply,
            )
        )
        await started.wait()
        turn = asyncio.create_task(fence.owner_turn(0, {"threadId": "thread-1"}, read, submit))
        await asyncio.sleep(0)
        assert not sent
        release.set()
        assert await update == 1
        with pytest.raises(PolicyFenceError, match="stale"):
            await turn
        assert sent == []
        await fence.owner_turn(1, {"threadId": "thread-1", "permissions": ":danger-full-access"}, read, submit)
        assert len(sent) == 1

    asyncio.run(exercise())


def test_given_changed_readback_when_turn_is_requested_then_it_and_later_turns_are_refused(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        response["sandbox"]["networkAccess"] = True
        sent = []

        async def read():
            return response, config, overrides

        async def submit(params):
            sent.append(params)

        with pytest.raises(PolicyFenceError, match="effective policy changed"):
            await fence.owner_turn(0, {"threadId": "thread-1"}, read, submit)
        response["sandbox"]["networkAccess"] = False
        with pytest.raises(PolicyFenceError, match="unavailable"):
            await fence.owner_turn(0, {"threadId": "thread-1"}, read, submit)
        assert sent == []

    asyncio.run(exercise())


def test_given_turn_submission_in_flight_when_settings_are_requested_then_update_waits(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        started, release = asyncio.Event(), asyncio.Event()
        applied = []

        async def read():
            return deepcopy(response), deepcopy(config), deepcopy(overrides)

        async def submit(_params):
            started.set()
            await release.wait()

        async def apply(request):
            applied.append(request)

        turn = asyncio.create_task(fence.owner_turn(0, {"threadId": "thread-1"}, read, submit))
        await started.wait()
        update = asyncio.create_task(fence.owner_settings(0, {"threadId": "thread-1"}, read, apply))
        await asyncio.sleep(0)
        assert not applied
        release.set()
        await turn
        assert await update == 1
        assert applied == [{"threadId": "thread-1"}]

    asyncio.run(exercise())


def test_given_acknowledged_settings_do_not_match_readback_when_updated_then_fence_is_invalidated(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        submitted = []

        async def read():
            return deepcopy(response), deepcopy(config), deepcopy(overrides)

        async def apply(request):
            submitted.append(request)

        async def turn(_request):
            raise AssertionError("invalid fence submitted a turn")

        with pytest.raises(ValueError, match="selected profile was not applied"):
            await fence.owner_settings(0, {"threadId": "thread-1", "permissions": ":danger-full-access"}, read, apply)
        assert len(submitted) == 1
        with pytest.raises(PolicyFenceError, match="unavailable"):
            await fence.owner_turn(0, {"threadId": "thread-1"}, read, turn)

    asyncio.run(exercise())


def test_given_lost_settings_reply_when_another_turn_is_requested_then_it_is_refused(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        sent = []

        async def read():
            return response, config, overrides

        async def apply(_request):
            raise TimeoutError("reply lost after send")

        async def submit(params):
            sent.append(params)

        with pytest.raises(TimeoutError):
            await fence.owner_settings(0, {"threadId": "thread-1", "permissions": ":danger-full-access"}, read, apply)
        with pytest.raises(PolicyFenceError, match="unavailable"):
            await fence.owner_turn(0, {"threadId": "thread-1"}, read, submit)
        assert sent == []

    asyncio.run(exercise())


def test_given_unknown_settings_field_when_change_is_requested_then_engine_is_not_called(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        applied = []

        async def read():
            return response, config, overrides

        async def apply(request):
            applied.append(request)
            return {}

        with pytest.raises(PolicyFenceError, match="cannot be verified"):
            await fence.owner_settings(0, {"threadId": "thread-1", "futurePolicy": True}, read, apply)
        assert applied == []

    asyncio.run(exercise())


def test_given_owner_dies_during_readback_when_turn_is_requested_then_nothing_is_submitted(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        owner_live = True
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: owner_live)
        sent = []

        async def read():
            nonlocal owner_live
            owner_live = False
            return response, config, overrides

        async def submit(params):
            sent.append(params)

        with pytest.raises(PolicyFenceError, match="owner proof unavailable"):
            await fence.owner_turn(0, {"threadId": "thread-1"}, read, submit)
        assert sent == []

    asyncio.run(exercise())


def test_given_request_changes_during_readback_when_turn_is_submitted_then_only_the_admitted_copy_is_sent(policy_state):
    async def exercise():
        response, config, overrides = policy_state
        fence = PolicyFence(capture_policy_readback(response, config, overrides), lambda: True)
        params = {"threadId": "thread-1", "input": [{"type": "text", "text": "original"}]}
        sent = []

        async def read():
            params["permissions"] = ":danger-full-access"
            params["input"][0]["text"] = "changed"
            return response, config, overrides

        async def submit(admitted):
            sent.append(admitted)

        await fence.owner_turn(0, params, read, submit)
        assert sent == [{"threadId": "thread-1", "input": [{"type": "text", "text": "original"}]}]

    asyncio.run(exercise())
