"""Resolve ENABLE_CLAUDEAI_MCP_SERVERS for Claude Code sessions from policy config."""

from __future__ import annotations

import fnmatch
import os
import tomllib
from pathlib import Path
from typing import Any

ENV_VAR = "ENABLE_CLAUDEAI_MCP_SERVERS"
DEFAULT_CONFIG_PATH = Path.home() / "projects" / "ai-harness" / "config" / "claude-connectors.toml"


def repo_name_from_path(path: Path | None) -> str:
    if path is None:
        return ""
    parts = path.resolve().parts
    if ".worktrees" in parts:
        idx = parts.index(".worktrees")
        if idx > 0:
            return parts[idx - 1]
    return path.name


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
) -> str:
    env_source = os.environ if existing_env is None else existing_env
    explicit = env_source.get(ENV_VAR)
    if explicit is not None and explicit.strip():
        return explicit.strip().lower()
    policy = _load_policy(config_path)
    if not policy:
        return "false"
    repo_name = repo_name_from_path(target_path)
    allow = policy.get("allow")
    if isinstance(allow, dict) and _matches_allowlist(session_name, repo_name, allow):
        return "true"
    return "true" if bool(policy.get("default_enabled", False)) else "false"
