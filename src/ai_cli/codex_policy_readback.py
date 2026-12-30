"""Compare policy-bearing fields of two Codex app-server readbacks.

This comparison is one part of turn admission. It does not establish exclusive
ownership, validate the requested policy, authenticate the config response, or prove that
the supplied thread overrides reflect what the server applied.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_TURN_FIELDS = frozenset(
    {
        "additionalContext",
        "approvalPolicy",
        "approvalsReviewer",
        "clientUserMessageId",
        "collaborationMode",
        "cwd",
        "cyberAccessProgram",
        "disabledPluginIds",
        "effort",
        "environments",
        "input",
        "model",
        "multiAgentMode",
        "outputSchema",
        "parentTurnId",
        "permissions",
        "personality",
        "responsesapiClientMetadata",
        "responsesapiClientMetadataPatch",
        "rootTurnId",
        "runtimeWorkspaceRoots",
        "sandboxPolicy",
        "serviceTier",
        "serviceTierForTurn",
        "summary",
        "threadId",
        "toolOutput",
        "turnTrigger",
    }
)


_SETTINGS_FIELDS = frozenset(
    {
        "threadId",
        "approvalPolicy",
        "approvalsReviewer",
        "collaborationMode",
        "cwd",
        "disabledPluginIds",
        "effort",
        "environments",
        "model",
        "multiAgentMode",
        "permissions",
        "personality",
        "sandboxPolicy",
        "serviceTier",
        "summary",
    }
)


class PolicyReadbackError(ValueError):
    """The server response cannot be used as a policy readback."""


def _absolute_path(value: object) -> bool:
    return isinstance(value, str) and bool(value) and Path(value).is_absolute()


def _valid_approval(value: object) -> bool:
    if isinstance(value, str):
        return value in {"untrusted", "on-request", "never"}
    if not isinstance(value, dict) or set(value) != {"granular"}:
        return False
    granular = value["granular"]
    if not isinstance(granular, dict):
        return False
    required = {"mcp_elicitations", "rules", "sandbox_approval"}
    allowed = required | {"request_permissions", "skill_approval"}
    return required <= granular.keys() <= allowed and all(type(v) is bool for v in granular.values())


def _is_codex_thread_viz_root(path_str: str, thread_id: str | None) -> bool:
    if not thread_id:
        return False
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).resolve()
    viz_root = codex_home / "visualizations"
    resolved = Path(path_str).resolve()
    return resolved.name == thread_id and resolved.is_relative_to(viz_root)


def sandbox_matches(actual: object, desired: dict[str, Any], cwd: str | None, thread_id: str | None = None) -> bool:
    """Compare an actual server sandbox policy against a desired one.

    For ``workspaceWrite``, normalizes ``cwd`` deduplication and allows Codex's own
    per-thread visualization directory under ``$CODEX_HOME/visualizations/.../<thread_id>``.
    """
    if actual == desired:
        return True
    if not isinstance(actual, dict) or actual.get("type") != desired.get("type"):
        return False
    if desired.get("type") != "workspaceWrite":
        return False
    for key in ("networkAccess", "excludeTmpdirEnvVar", "excludeSlashTmp"):
        if actual.get(key) != desired.get(key):
            return False
    actual_roots = actual.get("writableRoots")
    desired_roots = desired.get("writableRoots")
    if not isinstance(actual_roots, list) or not isinstance(desired_roots, list):
        return False
    cwd_set = {str(Path(cwd).resolve())} if isinstance(cwd, str) and cwd else set()
    actual_set = {str(Path(r).resolve()) for r in actual_roots if isinstance(r, str)} | cwd_set
    desired_set = {str(Path(r).resolve()) for r in desired_roots if isinstance(r, str)} | cwd_set
    if desired_set - actual_set:
        return False
    extra = actual_set - desired_set
    return all(_is_codex_thread_viz_root(root, thread_id) for root in extra)


def _environments_match(environments: object, expected_cwd: str, expected_roots: list[str]) -> bool:
    if environments is None:
        return True
    if not isinstance(environments, list) or len(environments) != 1:
        return False
    env = environments[0]
    if not isinstance(env, dict) or not env.keys() <= {"environmentId", "cwd", "runtimeWorkspaceRoots"}:
        return False
    env_id = env.get("environmentId")
    if not isinstance(env_id, str) or not env_id:
        return False
    if env.get("cwd") != expected_cwd:
        return False
    roots = env.get("runtimeWorkspaceRoots")
    if roots is None:
        return expected_roots in ([], [expected_cwd])
    return isinstance(roots, list) and roots == expected_roots


def _valid_sandbox(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if kind == "dangerFullAccess":
        return set(value) == {"type"}
    if kind == "readOnly":
        return set(value) == {"type", "networkAccess"} and type(value["networkAccess"]) is bool
    if kind == "externalSandbox":
        return (
            set(value) == {"type", "networkAccess"}
            and isinstance(value["networkAccess"], str)
            and value["networkAccess"] in {"restricted", "enabled"}
        )
    if kind != "workspaceWrite":
        return False
    expected = {"type", "writableRoots", "networkAccess", "excludeTmpdirEnvVar", "excludeSlashTmp"}
    if set(value) != expected:
        return False
    roots = value["writableRoots"]
    return (
        isinstance(roots, list)
        and all(_absolute_path(root) for root in roots)
        and all(type(value[key]) is bool for key in ("networkAccess", "excludeTmpdirEnvVar", "excludeSlashTmp"))
    )


def _encode(response: object, permissions_config: object, thread_overrides: object) -> bytes:
    if not isinstance(response, dict) or not isinstance(permissions_config, dict):
        raise PolicyReadbackError("policy or config readback is not an object")
    if not isinstance(thread_overrides, dict):
        raise PolicyReadbackError("thread configuration overrides are unavailable")
    config = permissions_config.get("config")
    if not isinstance(config, dict):
        raise PolicyReadbackError("config readback is incomplete")
    config_fields = {
        "permissions",
        "default_permissions",
        "sandbox_mode",
        "sandbox_workspace_write",
        "approval_policy",
        "approvals_reviewer",
    }
    if not config_fields <= config.keys():
        raise PolicyReadbackError("permission configuration is incomplete")
    definitions = config["permissions"]
    if definitions is not None and not isinstance(definitions, dict):
        raise PolicyReadbackError("permission profiles are invalid")
    try:
        thread = response["thread"]
        thread_id = thread["id"]
        cwd = response["cwd"]
        approval = response["approvalPolicy"]
        reviewer = response["approvalsReviewer"]
        sandbox = response["sandbox"]
        roots = response["runtimeWorkspaceRoots"]
        profile = response["activePermissionProfile"]
    except (KeyError, TypeError) as exc:
        raise PolicyReadbackError("policy readback is incomplete") from exc
    if not isinstance(thread_id, str) or not thread_id or not _absolute_path(cwd):
        raise PolicyReadbackError("policy thread or working directory is invalid")
    if not _valid_approval(approval):
        raise PolicyReadbackError("approval policy is invalid")
    if not isinstance(reviewer, str) or reviewer not in {"user", "auto_review", "guardian_subagent"}:
        raise PolicyReadbackError("approval reviewer is invalid")
    if not _valid_sandbox(sandbox):
        raise PolicyReadbackError("sandbox policy is invalid")
    if not isinstance(roots, list) or not all(_absolute_path(root) for root in roots):
        raise PolicyReadbackError("runtime workspace roots are invalid")
    if profile is not None and (
        not isinstance(profile, dict) or not isinstance(profile.get("id"), str) or not profile["id"]
    ):
        raise PolicyReadbackError("active permission profile is invalid")
    if profile is not None:
        if not set(profile) <= {"id", "extends"} or not isinstance(profile.get("extends"), (str, type(None))):
            raise PolicyReadbackError("active permission profile is invalid")
        if not profile["id"].startswith(":") and (definitions is None or profile["id"] not in definitions):
            raise PolicyReadbackError("named permission profile configuration is missing")
    relevant = {
        "thread": thread_id,
        "cwd": cwd,
        "approvalPolicy": approval,
        "approvalsReviewer": reviewer,
        "sandbox": sandbox,
        "runtimeWorkspaceRoots": roots,
        "activePermissionProfile": profile,
        "permissionsConfiguration": {key: config[key] for key in config_fields},
        "threadOverrides": thread_overrides,
    }
    try:
        return json.dumps(relevant, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise PolicyReadbackError("policy readback is not valid JSON") from exc


@dataclass(frozen=True)
class PolicyReadback:
    """An immutable, exact comparison value; its contents are not printable."""

    _encoded: bytes = field(repr=False)

    def matches_settings_notification(
        self, notification: object, permissions_config: object, thread_overrides: object
    ) -> bool:
        """Compare a server settings notification, without proving its correlation.

        The caller must authenticate the source and establish that this notification
        describes the current thread state under exclusive, serialized ingress.
        Multiple or absent environments cannot establish the effective roots.
        """
        if not isinstance(notification, dict):
            return False
        state = notification.get("threadSettings")
        required = {"cwd", "approvalPolicy", "approvalsReviewer", "sandboxPolicy", "activePermissionProfile"}
        if not isinstance(state, dict) or not required <= state.keys():
            return False
        environments = state.get("environments")
        if not isinstance(environments, list) or len(environments) != 1:
            return False
        environment = environments[0]
        if (
            not isinstance(environment, dict)
            or not isinstance(environment.get("environmentId"), str)
            or not environment["environmentId"]
            or environment.get("cwd") != state.get("cwd")
        ):
            return False
        response = {
            "thread": {"id": notification.get("threadId")},
            "cwd": state.get("cwd"),
            "approvalPolicy": state.get("approvalPolicy"),
            "approvalsReviewer": state.get("approvalsReviewer"),
            "sandbox": state.get("sandboxPolicy"),
            "runtimeWorkspaceRoots": environment.get("runtimeWorkspaceRoots"),
            "activePermissionProfile": state.get("activePermissionProfile"),
        }
        return self.matches(response, permissions_config, thread_overrides)

    def allows_queue_start(self, request: object) -> bool:
        if not isinstance(request, dict) or not request.keys() <= {"threadId", "queuedSubmissionId"}:
            return False
        if request.get("threadId") != json.loads(self._encoded)["thread"]:
            return False
        submission = request.get("queuedSubmissionId")
        return submission is None or (isinstance(submission, str) and bool(submission))

    def allows_settings(self, request: object) -> bool:
        """Reject updates that cannot be reconciled before they reach the engine."""
        if not isinstance(request, dict) or not request.keys() <= _SETTINGS_FIELDS:
            return False
        baseline = json.loads(self._encoded)
        if request.get("threadId") != baseline["thread"] or baseline["threadOverrides"]:
            return False
        selected = request.get("permissions")
        sandbox = request.get("sandboxPolicy")
        if selected is not None and (selected not in (":danger-full-access", ":read-only") or sandbox is not None):
            return False
        if sandbox is not None and not _valid_sandbox(sandbox):
            return False
        if request.get("cwd") is not None and not _absolute_path(request["cwd"]):
            return False
        if request.get("approvalPolicy") is not None and not _valid_approval(request["approvalPolicy"]):
            return False
        req_cwd = request.get("cwd")
        expected_cwd = req_cwd if isinstance(req_cwd, str) else str(baseline["cwd"])
        if not _environments_match(request.get("environments"), expected_cwd, baseline["runtimeWorkspaceRoots"]):
            return False
        reviewer = request.get("approvalsReviewer")
        return reviewer is None or reviewer in ("user", "auto_review", "guardian_subagent")

    def allows_turn(self, params: object) -> bool:
        """Check request policy fields; the caller must hold ownership through submission."""
        if not isinstance(params, dict) or not params.keys() <= _TURN_FIELDS:
            return False
        baseline = json.loads(self._encoded)
        if params.get("threadId") != baseline["thread"]:
            return False
        if any(params.get(key) is not None for key in ("sandboxPolicy", "runtimeWorkspaceRoots")):
            return False
        if not _environments_match(params.get("environments"), baseline["cwd"], baseline["runtimeWorkspaceRoots"]):
            return False
        requested_profile = params.get("permissions")
        if requested_profile is not None:
            profile = baseline["activePermissionProfile"]
            if not (
                isinstance(profile, dict)
                and profile.get("id") == requested_profile
                and (
                    (requested_profile == ":danger-full-access" and baseline["sandbox"] == {"type": "dangerFullAccess"})
                    or (
                        requested_profile == ":read-only"
                        and baseline["sandbox"] == {"type": "readOnly", "networkAccess": False}
                    )
                )
                and not baseline["threadOverrides"]
            ):
                return False
        for key in ("cwd", "approvalPolicy", "approvalsReviewer"):
            requested = params.get(key)
            if requested is not None:
                try:
                    if json.dumps(requested, sort_keys=True, allow_nan=False) != json.dumps(
                        baseline[key], sort_keys=True, allow_nan=False
                    ):
                        return False
                except (TypeError, ValueError):
                    return False
        return True

    def after_settings(self, request: object, notification: object, permissions_config: object) -> PolicyReadback:
        """Reconcile a matching server notification after an acknowledged owner update.

        The caller must serialize requests, prove the owner, and associate the
        notification with this update. Without that boundary this is not an
        effective-policy attestation.
        """
        baseline = json.loads(self._encoded)
        if not isinstance(request, dict) or not request.keys() <= _SETTINGS_FIELDS:
            raise PolicyReadbackError("settings request is invalid")
        if not isinstance(notification, dict) or request.get("threadId") != baseline["thread"]:
            raise PolicyReadbackError("settings thread does not match")
        if notification.get("threadId") != baseline["thread"]:
            raise PolicyReadbackError("settings notification thread does not match")
        state = notification.get("threadSettings")
        required = {"cwd", "approvalPolicy", "approvalsReviewer", "sandboxPolicy", "activePermissionProfile"}
        if not isinstance(state, dict) or not required <= state.keys() or baseline["threadOverrides"]:
            raise PolicyReadbackError("settings state or thread overrides cannot be verified")
        response = {
            "thread": {"id": baseline["thread"]},
            "cwd": state.get("cwd"),
            "approvalPolicy": state.get("approvalPolicy"),
            "approvalsReviewer": state.get("approvalsReviewer"),
            "sandbox": state.get("sandboxPolicy"),
            "runtimeWorkspaceRoots": baseline["runtimeWorkspaceRoots"],
            "activePermissionProfile": state.get("activePermissionProfile"),
        }
        original = {
            "thread": {"id": baseline["thread"]},
            "cwd": baseline["cwd"],
            "approvalPolicy": baseline["approvalPolicy"],
            "approvalsReviewer": baseline["approvalsReviewer"],
            "sandbox": baseline["sandbox"],
            "runtimeWorkspaceRoots": baseline["runtimeWorkspaceRoots"],
            "activePermissionProfile": baseline["activePermissionProfile"],
        }
        if not self.matches(original, permissions_config, baseline["threadOverrides"]):
            raise PolicyReadbackError("permission configuration changed")
        for key in ("cwd", "approvalPolicy", "approvalsReviewer"):
            expected = request.get(key) if request.get(key) is not None else baseline[key]
            if json.dumps(response[key], sort_keys=True) != json.dumps(expected, sort_keys=True):
                raise PolicyReadbackError("settings response does not match request")
        req_cwd = request.get("cwd")
        expected_cwd = req_cwd if isinstance(req_cwd, str) else str(baseline["cwd"])
        if not _environments_match(request.get("environments"), expected_cwd, baseline["runtimeWorkspaceRoots"]):
            raise PolicyReadbackError("settings environments cannot be verified")
        selected = request.get("permissions")
        sandbox = request.get("sandboxPolicy")
        if selected is not None and sandbox is not None:
            raise PolicyReadbackError("settings request has conflicting policies")
        if selected is not None:
            profile = response["activePermissionProfile"]
            if not isinstance(selected, str) or not isinstance(profile, dict) or profile.get("id") != selected:
                raise PolicyReadbackError("selected profile was not applied")
            builtin_sandbox = {
                ":danger-full-access": {"type": "dangerFullAccess"},
                ":read-only": {"type": "readOnly", "networkAccess": False},
            }
            if selected not in builtin_sandbox or response["sandbox"] != builtin_sandbox[selected]:
                raise PolicyReadbackError("selected profile cannot be verified")
        elif sandbox is not None:
            if response["activePermissionProfile"] is not None or not sandbox_matches(
                response["sandbox"], sandbox, response["cwd"], baseline["thread"]
            ):
                raise PolicyReadbackError("selected sandbox was not applied")
        elif (
            response["sandbox"] != baseline["sandbox"]
            or response["activePermissionProfile"] != baseline["activePermissionProfile"]
        ):
            raise PolicyReadbackError("unrequested policy change")
        if not isinstance(permissions_config, dict):
            raise PolicyReadbackError("permissions config must be a mapping")
        return capture_policy_readback(response, permissions_config, baseline["threadOverrides"])

    def matches(self, response: object, permissions_config: object, thread_overrides: object) -> bool:
        try:
            return self._encoded == _encode(response, permissions_config, thread_overrides)
        except PolicyReadbackError:
            return False


def capture_policy_readback(
    response: dict[str, Any], permissions_config: dict[str, Any], thread_overrides: dict[str, Any]
) -> PolicyReadback:
    """Compare thread and config/read results under an independently enforced ownership boundary."""
    return PolicyReadback(_encode(response, permissions_config, thread_overrides))
