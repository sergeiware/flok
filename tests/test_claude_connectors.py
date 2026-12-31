"""Tests for ai_cli.claude_connectors."""

from __future__ import annotations

from pathlib import Path

from ai_cli import claude_connectors as cc


def _write_policy(path: Path) -> Path:
    path.write_text(
        "schema_version = 1\ndefault_enabled = false\n[allow]\n"
        'session_globs = ["*-fm-*", "ops-*"]\n'
        'repo_names = ["personal-repo"]\n'
        "[groups.coordinator]\n"
        'session_globs = ["*-fm-*"]\n'
        'disallowed_tools = ["mcp__claude_ai_Slack__*", "mcp__claude_ai_Slides__*"]\n',
        encoding="utf-8",
        newline="\n",
    )
    return path


def test_repo_name_from_worktree_and_plain_path(tmp_path: Path) -> None:
    wt = tmp_path / "coding-repo" / ".worktrees" / "worker-1"
    wt.mkdir(parents=True)
    assert cc.repo_name_from_path(wt) == "coding-repo"
    plain = tmp_path / "personal-repo"
    plain.mkdir()
    assert cc.repo_name_from_path(plain) == "personal-repo"


def test_coding_sessions_disable_connectors_and_allowlist_enables(tmp_path: Path) -> None:
    cfg = _write_policy(tmp_path / "claude-connectors.toml")
    wt_code = tmp_path / "coding-repo" / ".worktrees" / "worker-1"
    wt_code.mkdir(parents=True)
    assert cc.resolve_connector_env_value("worker-1", wt_code, existing_env={}, config_path=cfg) == "false"
    assert cc.resolve_connector_env_value("proj-fm-lead", wt_code, existing_env={}, config_path=cfg) == "true"
    wt_personal = tmp_path / "personal-repo" / ".worktrees" / "custom-1"
    wt_personal.mkdir(parents=True)
    assert cc.resolve_connector_env_value("custom-1", wt_personal, existing_env={}, config_path=cfg) == "true"


def test_explicit_env_override_wins(tmp_path: Path) -> None:
    cfg = _write_policy(tmp_path / "claude-connectors.toml")
    assert (
        cc.resolve_connector_env_value(
            "worker-1",
            tmp_path / "coding-repo",
            existing_env={cc.ENV_VAR: "true"},
            config_path=cfg,
        )
        == "true"
    )


def test_disallowed_tools_flags_for_group_and_explicit_override(tmp_path: Path) -> None:
    cfg = _write_policy(tmp_path / "claude-connectors.toml")
    assert cc.claude_disallowed_tools_flags("worker-1", config_path=cfg) == []
    assert cc.claude_disallowed_tools_flags("proj-fm-lead", config_path=cfg) == [
        "--disallowedTools",
        "mcp__claude_ai_Slack__*,mcp__claude_ai_Slides__*",
    ]
    assert (
        cc.claude_disallowed_tools_flags(
            "proj-fm-lead",
            existing_args=["--disallowedTools", "Bash"],
            config_path=cfg,
        )
        == []
    )
