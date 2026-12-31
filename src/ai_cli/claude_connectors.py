"""Resolve ENABLE_CLAUDEAI_MCP_SERVERS for Claude Code sessions from policy config."""

from __future__ import annotations

import fnmatch
import os
import tomllib
from pathlib import Path
from typing import Any

ENV_VAR = "ENABLE_CLAUDEAI_MCP_SERVERS"
OVERRIDE_VAR = "AI_CLI_CLAUDE_CONNECTORS"
DEFAULT_CONFIG_PATH = Path.home() / "projects" / "ai-harness" / "config" / "claude-connectors.toml"


def repo_name_from_path(path: Path | None) -> str:
    if path is None:
        return ""
    resolved = path.resolve()
    parts = resolved.parts
    if ".worktrees" in parts:
        idx = parts.index(".worktrees")
        if idx > 0:
            return parts[idx - 1]
    return next((p.name for p in (resolved, *resolved.parents) if (p / ".git").exists()), path.name)


def _load_policy(config_path: Path) -> dict[str, Any]:
    try:
        raw = config_path.read_bytes()
    except OSError:
        return {}
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _matches_allowlist(session_name: str, repo_name: str, allow: dict[str, Any]) -> bool:
    globs = allow.get("session_globs")
    lowered_session = session_name.lower()
    if (
        isinstance(globs, list)
        and lowered_session
        and any(isinstance(p, str) and fnmatch.fnmatch(lowered_session, p.lower()) for p in globs)
    ):
        return True
    repos = allow.get("repo_names")
    lowered_repo = repo_name.lower()
    if isinstance(repos, list) and lowered_repo:
        return any(isinstance(r, str) and lowered_repo == r.lower() for r in repos)
    return False


def resolve_connector_env_value(
    session_name: str = "",
    target_path: Path | None = None,
    *,
    existing_env: dict[str, str] | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> str | None:
    """``"true"`` or ``"false"`` from the override or the policy; None leaves Claude Code's own setting.

    ``ENV_VAR`` itself is never read: a launcher exports it, so the sessions it starts
    would inherit its answer instead of their own.
    """
    env_source = os.environ if existing_env is None else existing_env
    override = env_source.get(OVERRIDE_VAR, "").strip().lower()
    if override in ("true", "false"):
        return override
    policy = _load_policy(config_path)
    repo_name = repo_name_from_path(target_path)
    allow = policy.get("allow")
    if isinstance(allow, dict) and _matches_allowlist(session_name, repo_name, allow):
        return "true"
    default = policy.get("default_enabled")
    return str(default).lower() if isinstance(default, bool) else None


def resolve_disallowed_tools(
    session_name: str = "",
    target_path: Path | None = None,
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> list[str]:
    policy = _load_policy(config_path)
    groups = policy.get("groups")
    if not isinstance(groups, dict):
        return []
    repo_name = repo_name_from_path(target_path)
    patterns: list[str] = []
    seen: set[str] = set()
    for group in groups.values():
        if not isinstance(group, dict):
            continue
        if not _matches_allowlist(session_name, repo_name, group):
            continue
        raw = group.get("disallowed_tools")
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str) and item and item not in seen:
                seen.add(item)
                patterns.append(item)
    return patterns


def claude_disallowed_tools_flags(
    session_name: str = "",
    target_path: Path | None = None,
    *,
    existing_args: list[str] | tuple[str, ...] = (),
    config_path: Path = DEFAULT_CONFIG_PATH,
    patterns: list[str] | None = None,
) -> list[str]:
    if any(arg == "--disallowedTools" or arg.startswith("--disallowedTools=") for arg in existing_args):
        return []
    if patterns is None:
        patterns = resolve_disallowed_tools(session_name, target_path, config_path=config_path)
    if not patterns:
        return []
    return ["--disallowedTools", ",".join(patterns)]
