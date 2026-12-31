"""Tests for ai_cli.claude_connectors."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import posix_shell
import pytest

from ai_cli import claude_connectors as cc
from ai_cli.session_launch.engine_command import build_tmux_env_flags
from ai_cli.session_script import get_engine_script

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the session script runs under bash")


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


@pytest.mark.parametrize(
    ("env", "expected"),
    [({cc.OVERRIDE_VAR: "true"}, "true"), ({cc.ENV_VAR: "true"}, "false")],
    ids=["the override wins", "the launching session's own answer is not inherited"],
)
def test_only_the_override_variable_beats_the_policy(tmp_path: Path, env: dict[str, str], expected: str) -> None:
    cfg = _write_policy(tmp_path / "claude-connectors.toml")
    assert (
        cc.resolve_connector_env_value("worker-1", tmp_path / "coding-repo", existing_env=env, config_path=cfg)
        == expected
    )


@pytest.mark.parametrize("content", [None, "not = [toml", "schema_version = 1\n"], ids=["missing", "broken", "silent"])
def test_without_a_usable_policy_the_setting_is_left_alone(tmp_path: Path, content: str | None) -> None:
    cfg = tmp_path / "claude-connectors.toml"
    if content is not None:
        cfg.write_text(content, encoding="utf-8", newline="\n")
    assert cc.resolve_connector_env_value("worker-1", tmp_path, existing_env={}, config_path=cfg) is None


def _script(name: str, worktree: Path) -> str:
    return get_engine_script(
        engine="c",
        ai_name=name,
        session=f"{name}-tmux",
        prefix="myproject",
        project_prefix="myproject",
        worktree_dir=str(worktree),
    )


def _launched_value(
    tmp_path: Path, name: str, *, python: str | None = None, inherited: str = "", override: str = ""
) -> tuple[str, str]:
    """The connector setting the generated script exports, and what it wrote to the launch log."""
    broken = tmp_path / "bin"
    broken.mkdir(exist_ok=True)
    (broken / "python3").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    (broken / "python3").chmod(0o755)
    script = _script(name, tmp_path)
    if python is not None:
        script = script.replace(shlex.quote(sys.executable), python)
    start = script.index("    # BEGIN RUN STATE agent-identity-env")
    log = tmp_path / "launch.log"
    log.touch()
    harness = tmp_path / "identity.sh"
    harness.write_text(
        f"engine=c\nai_name={name}\n_ai_launch_log={shlex.quote(str(log))}\n"
        f"{script[start : script.index('    # END RUN STATE', start)]}\n"
        'printf "%s" "${ENABLE_CLAUDEAI_MCP_SERVERS-unset}"\n',
        encoding="utf-8",
        newline="\n",
    )
    env = {k: v for k, v in os.environ.items() if k not in (cc.ENV_VAR, cc.OVERRIDE_VAR)}
    env |= {"HOME": str(tmp_path), "PATH": f"{broken}{os.pathsep}{env['PATH']}"}
    if inherited:
        env[cc.ENV_VAR] = inherited
    if override:
        env[cc.OVERRIDE_VAR] = override
    done = subprocess.run(
        [posix_shell.require_bash(), str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        cwd=tmp_path,
        env=env,
    )
    return done.stdout, log.read_text(encoding="utf-8")


@posix_only
def test_the_generated_script_asks_the_policy_on_every_launch(tmp_path: Path) -> None:
    assert _launched_value(tmp_path, "ops-1") == ("unset", "")
    cfg = tmp_path / "projects" / "ai-harness" / "config" / cc.DEFAULT_CONFIG_PATH.name
    cfg.parent.mkdir(parents=True)
    _write_policy(cfg)
    assert _launched_value(tmp_path, "ops-1", inherited="false") == ("true", "")
    assert _launched_value(tmp_path, "worker-1", inherited="true") == ("false", "")


@posix_only
def test_a_failed_policy_lookup_is_logged_and_changes_nothing(tmp_path: Path) -> None:
    value, log = _launched_value(tmp_path, "ops-1", python="false")
    assert value == "unset"
    assert log.count("claude connectors: policy lookup failed") == 1


@posix_only
def test_an_override_reaches_the_pane_and_only_that_session(tmp_path: Path) -> None:
    flags = build_tmux_env_flags({cc.OVERRIDE_VAR: "true"})
    assert f"{cc.OVERRIDE_VAR}=true" in flags
    assert not any(cc.OVERRIDE_VAR in flag for flag in build_tmux_env_flags({}))
    cfg = tmp_path / "projects" / "ai-harness" / "config" / cc.DEFAULT_CONFIG_PATH.name
    cfg.parent.mkdir(parents=True)
    _write_policy(cfg)
    assert _launched_value(tmp_path, "worker-1", override="true") == ("true", "")
    assert "unset AI_CLI_CLAUDE_CONNECTORS" in _script("worker-1", tmp_path)


def test_a_subdirectory_of_a_checkout_has_the_checkouts_name(tmp_path: Path) -> None:
    deep = tmp_path / "personal-repo" / "src" / "pkg"
    deep.mkdir(parents=True)
    (tmp_path / "personal-repo" / ".git").mkdir()
    assert cc.repo_name_from_path(deep) == "personal-repo"
    assert cc.repo_name_from_path(tmp_path / "personal-repo" / ".worktrees" / "s" / "x") == "personal-repo"


def test_the_generated_script_applies_a_group_that_matches_by_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "claude-connectors.toml"
    cfg.write_text(
        '[groups.g]\nrepo_names = ["personal-repo"]\ndisallowed_tools = ["mcp__claude_ai_Slack__*"]\n',
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(cc.claude_disallowed_tools_flags, "__kwdefaults__", {"existing_args": (), "config_path": cfg})
    assert "mcp__claude_ai_Slack__" in _script("worker-1", tmp_path / "personal-repo")
    assert "mcp__claude_ai_Slack__" not in _script("worker-1", tmp_path / "other-repo")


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
