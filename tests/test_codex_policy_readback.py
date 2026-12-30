"""Security contract for comparing two app-server policy readbacks.

A turn admission test cannot cheaply enumerate every permission field or malformed
response. This contract also guards against accepting Python's bool/int equality.
"""

from copy import deepcopy
from pathlib import Path

import pytest

from ai_cli.codex_policy_readback import PolicyReadbackError, capture_policy_readback

_WORKSPACE = str(Path("/workspace").resolve())
_SHARED = str(Path("/shared").resolve())
_OTHER = str(Path("/other").resolve())
_ROOT = str(Path("/").resolve())


@pytest.fixture
def readback():
    return {
        "thread": {"id": "thread-1"},
        "cwd": _WORKSPACE,
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
        "sandbox": {
            "type": "workspaceWrite",
            "writableRoots": [_SHARED],
            "networkAccess": False,
            "excludeTmpdirEnvVar": True,
            "excludeSlashTmp": True,
        },
        "runtimeWorkspaceRoots": [_WORKSPACE],
        "activePermissionProfile": {"id": "custom", "extends": None},
    }


@pytest.fixture
def permissions_config():
    return {
        "config": {
            "permissions": {"custom": {"filesystem": {_SHARED: "write"}, "network": {"enabled": False}}},
            "default_permissions": "custom",
            "sandbox_mode": "workspace-write",
            "sandbox_workspace_write": {"network_access": False, "writable_roots": [_SHARED]},
            "approval_policy": "on-request",
            "approvals_reviewer": "user",
        }
    }


def test_given_unchanged_scoped_readback_when_compared_then_it_matches(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    changed_order = dict(reversed(list(readback.items())))
    assert baseline.matches(changed_order, deepcopy(permissions_config), {})


def test_given_settings_notification_when_policy_or_environment_changes_then_comparison_fails(
    readback, permissions_config
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    notification = {
        "threadId": readback["thread"]["id"],
        "threadSettings": {
            "cwd": readback["cwd"],
            "approvalPolicy": readback["approvalPolicy"],
            "approvalsReviewer": readback["approvalsReviewer"],
            "sandboxPolicy": deepcopy(readback["sandbox"]),
            "activePermissionProfile": deepcopy(readback["activePermissionProfile"]),
            "environments": [{"environmentId": "local", "cwd": readback["cwd"], "runtimeWorkspaceRoots": [_WORKSPACE]}],
        },
    }
    assert baseline.matches_settings_notification(notification, permissions_config, {})
    altered = deepcopy(notification)
    altered["threadSettings"]["sandboxPolicy"]["excludeSlashTmp"] = False
    assert not baseline.matches_settings_notification(altered, permissions_config, {})
    altered = deepcopy(notification)
    altered["threadSettings"]["environments"][0]["runtimeWorkspaceRoots"] = [_ROOT]
    assert not baseline.matches_settings_notification(altered, permissions_config, {})
    altered = deepcopy(notification)
    altered["threadSettings"]["environments"].append(deepcopy(altered["threadSettings"]["environments"][0]))
    assert not baseline.matches_settings_notification(altered, permissions_config, {})
    assert not baseline.matches_settings_notification(notification, permissions_config, {"thread_override": True})
    readback["activePermissionProfile"] = None
    baseline = capture_policy_readback(readback, permissions_config, {})
    notification["threadSettings"].pop("activePermissionProfile")
    assert not baseline.matches_settings_notification(notification, permissions_config, {})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("thread", {"id": "thread-2"}),
        ("cwd", _OTHER),
        ("approvalPolicy", "never"),
        ("approvalsReviewer", "auto_review"),
        ("runtimeWorkspaceRoots", [_ROOT]),
        ("activePermissionProfile", {"id": "different", "extends": None}),
    ],
)
def test_given_changed_policy_or_thread_when_compared_then_it_does_not_match(
    readback, permissions_config, field, value
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    readback[field] = value
    assert not baseline.matches(readback, permissions_config, {})


@pytest.mark.parametrize(
    ("field", "value"),
    [("writableRoots", [_ROOT]), ("networkAccess", True), ("excludeTmpdirEnvVar", False), ("excludeSlashTmp", False)],
)
def test_given_changed_sandbox_scope_when_compared_then_it_does_not_match(readback, permissions_config, field, value):
    baseline = capture_policy_readback(readback, permissions_config, {})
    readback["sandbox"][field] = value
    assert not baseline.matches(readback, permissions_config, {})


def test_given_a_named_profile_definition_changes_when_compared_then_it_does_not_match(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    permissions_config["config"]["permissions"]["custom"]["network"]["enabled"] = True
    assert not baseline.matches(readback, permissions_config, {})


@pytest.mark.parametrize(
    ("field", "value"),
    [("thread", {}), ("sandbox", None), ("approvalPolicy", None), ("runtimeWorkspaceRoots", None)],
)
def test_given_incomplete_readback_when_captured_then_it_is_rejected(readback, permissions_config, field, value):
    readback[field] = value
    with pytest.raises(PolicyReadbackError):
        capture_policy_readback(readback, permissions_config, {})


def test_given_original_response_is_mutated_when_compared_then_baseline_is_unchanged(readback, permissions_config):
    original = deepcopy(readback)
    baseline = capture_policy_readback(readback, permissions_config, {})
    readback["sandbox"]["networkAccess"] = True
    assert baseline.matches(original, permissions_config, {})
    assert not baseline.matches(readback, permissions_config, {})


def test_given_boolean_is_replaced_by_number_when_compared_then_it_does_not_match(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    readback["sandbox"]["networkAccess"] = 0
    assert not baseline.matches(readback, permissions_config, {})


@pytest.mark.parametrize(
    "sandbox",
    [
        {"type": "futurePolicy"},
        {"type": "workspaceWrite", "networkAccess": True},
        {
            "type": "workspaceWrite",
            "writableRoots": ["relative"],
            "networkAccess": False,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        },
        {"type": "readOnly", "networkAccess": 0},
    ],
)
def test_given_unsupported_or_incomplete_sandbox_when_captured_then_it_is_rejected(
    readback, permissions_config, sandbox
):
    readback["sandbox"] = sandbox
    with pytest.raises(PolicyReadbackError):
        capture_policy_readback(readback, permissions_config, {})


def test_given_unrecognized_approval_policy_when_captured_then_it_is_rejected(readback, permissions_config):
    readback["approvalPolicy"] = "future-policy"
    with pytest.raises(PolicyReadbackError):
        capture_policy_readback(readback, permissions_config, {})


def test_given_a_missing_named_profile_when_captured_then_it_is_rejected(readback):
    with pytest.raises(PolicyReadbackError):
        capture_policy_readback(readback, {"config": {"permissions": {}}}, {})


def test_given_an_invalid_reviewer_when_compared_then_it_does_not_match(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    readback["approvalsReviewer"] = []
    assert not baseline.matches(readback, permissions_config, {})


@pytest.mark.parametrize("field", ["permissions", "default_permissions", "sandbox_workspace_write"])
def test_given_missing_server_configuration_when_captured_then_it_is_rejected(readback, permissions_config, field):
    del permissions_config["config"][field]
    with pytest.raises(PolicyReadbackError):
        capture_policy_readback(readback, permissions_config, {})


def test_given_config_permissions_null_and_builtin_profile_when_captured_then_it_matches(readback, permissions_config):
    readback["activePermissionProfile"] = {"id": ":workspace", "extends": None}
    permissions_config["config"]["permissions"] = None
    baseline = capture_policy_readback(readback, permissions_config, {})
    assert baseline.matches(readback, permissions_config, {})


def test_given_thread_configuration_overrides_change_when_compared_then_it_does_not_match(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    assert not baseline.matches(readback, permissions_config, {'permissions.custom.filesystem."/private"': "deny"})


def test_given_thread_configuration_overrides_are_unavailable_when_captured_then_it_is_rejected(
    readback, permissions_config
):
    with pytest.raises(PolicyReadbackError):
        capture_policy_readback(readback, permissions_config, None)


def test_given_a_matching_thread_and_no_policy_override_when_turn_is_checked_then_it_is_allowed(
    readback, permissions_config
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    assert baseline.allows_turn(
        {
            "threadId": "thread-1",
            "input": [{"type": "text", "text": "hello", "text_elements": []}],
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "cwd": _WORKSPACE,
            "permissions": None,
            "sandboxPolicy": None,
            "runtimeWorkspaceRoots": None,
        }
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("threadId", "thread-2"),
        ("cwd", _OTHER),
        ("approvalPolicy", "never"),
        ("approvalsReviewer", "auto_review"),
        ("permissions", "custom"),
        ("sandboxPolicy", {"type": "dangerFullAccess"}),
        ("runtimeWorkspaceRoots", [_WORKSPACE]),
        ("newPolicyField", None),
    ],
)
def test_given_a_turn_changes_or_may_change_policy_when_checked_then_it_is_rejected(
    readback, permissions_config, field, value
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    params = {"threadId": "thread-1", field: value}
    assert not baseline.allows_turn(params)


def test_given_turn_params_are_missing_or_malformed_when_checked_then_they_are_rejected(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    assert not baseline.allows_turn({})
    assert not baseline.allows_turn(None)
    assert not baseline.allows_turn({"threadId": ["thread-1"]})


def test_given_confirmed_full_access_change_when_next_turn_repeats_profile_then_new_policy_allows_it(
    readback, permissions_config
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    change = {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"}
    notification = {
        "threadId": "thread-1",
        "threadSettings": {
            "cwd": _WORKSPACE,
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "dangerFullAccess"},
            "activePermissionProfile": {"id": ":danger-full-access", "extends": None},
        },
    }
    updated = baseline.after_settings(change, notification, permissions_config)
    turn = {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"}
    assert not baseline.allows_turn(turn)
    assert updated.allows_turn(turn)


@pytest.mark.parametrize(
    ("field", "value"),
    [("threadId", "thread-2"), ("approvalPolicy", "on-request"), ("permissions", ":read-only")],
)
def test_given_settings_notification_conflicts_with_request_when_reconciled_then_it_is_rejected(
    readback, permissions_config, field, value
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    change = {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"}
    notification = {
        "threadId": "thread-1",
        "threadSettings": {
            "cwd": _WORKSPACE,
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "dangerFullAccess"},
            "activePermissionProfile": {"id": ":danger-full-access", "extends": None},
        },
    }
    change[field] = value
    with pytest.raises(PolicyReadbackError):
        baseline.after_settings(change, notification, permissions_config)


def test_given_profile_has_thread_overrides_when_next_turn_reapplies_it_then_it_is_rejected(
    readback, permissions_config
):
    readback["approvalPolicy"] = "never"
    readback["sandbox"] = {"type": "dangerFullAccess"}
    readback["activePermissionProfile"] = {"id": ":danger-full-access", "extends": None}
    baseline = capture_policy_readback(readback, permissions_config, {"permissions.override": "value"})
    assert not baseline.allows_turn({"threadId": "thread-1", "permissions": ":danger-full-access"})


def test_given_full_access_profile_with_read_only_sandbox_when_reconciled_then_it_is_rejected(
    readback, permissions_config
):
    baseline = capture_policy_readback(readback, permissions_config, {})
    change = {"threadId": "thread-1", "permissions": ":danger-full-access", "approvalPolicy": "never"}
    notification = {
        "threadId": "thread-1",
        "threadSettings": {
            "cwd": _WORKSPACE,
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            "activePermissionProfile": {"id": ":danger-full-access", "extends": None},
        },
    }
    with pytest.raises(PolicyReadbackError):
        baseline.after_settings(change, notification, permissions_config)


def test_given_read_only_profile_when_turn_repeats_it_then_it_is_allowed(readback, permissions_config):
    readback["sandbox"] = {"type": "readOnly", "networkAccess": False}
    readback["activePermissionProfile"] = {"id": ":read-only", "extends": None}
    baseline = capture_policy_readback(readback, permissions_config, {})
    assert baseline.allows_turn({"threadId": "thread-1", "permissions": ":read-only"})


def test_given_notification_omits_profile_when_reconciled_then_it_is_rejected(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    notification = {
        "threadId": "thread-1",
        "threadSettings": {
            "cwd": _WORKSPACE,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        },
    }
    with pytest.raises(PolicyReadbackError):
        baseline.after_settings(
            {"threadId": "thread-1", "sandboxPolicy": notification["threadSettings"]["sandboxPolicy"]},
            notification,
            permissions_config,
        )


def test_given_legacy_sandbox_with_active_profile_when_reconciled_then_it_is_rejected(readback, permissions_config):
    baseline = capture_policy_readback(readback, permissions_config, {})
    sandbox = {"type": "readOnly", "networkAccess": False}
    notification = {
        "threadId": "thread-1",
        "threadSettings": {
            "cwd": _WORKSPACE,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandboxPolicy": sandbox,
            "activePermissionProfile": {"id": "custom", "extends": None},
        },
    }
    with pytest.raises(PolicyReadbackError):
        baseline.after_settings({"threadId": "thread-1", "sandboxPolicy": sandbox}, notification, permissions_config)
