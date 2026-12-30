"""Tests for [session.cgroup] tool_command_join and BASH_ENV forwarding."""

from __future__ import annotations

import pytest

from ai_cli import codex_headless, config, session_script


def test_parse_session_cgroup_limits_accepts_tool_command_join() -> None:
    limits = config.parse_session_cgroup_limits({"tool_command_join": "~/.hooks/join.sh"})

    assert limits.tool_command_join == "~/.hooks/join.sh"
    assert not limits.is_empty()
    assert limits.systemd_properties() == []


def test_parse_session_cgroup_limits_rejects_empty_tool_command_join() -> None:
    with pytest.raises(ValueError, match="tool_command_join"):
        config.parse_session_cgroup_limits({"tool_command_join": "   "})


def test_session_scope_blocks_exports_bash_env_without_empty_set_property() -> None:
    limits = config.SessionCgroupLimits(tool_command_join="~/.hooks/join.sh")

    _, wrap, _, _ = session_script.session_scope_blocks("ai_cli-demo.slice", cgroup_limits=limits)

    assert 'export BASH_ENV="$HOME/.hooks/join.sh"' in wrap
    assert "set-property" not in wrap


def test_codex_headless_shell_environment_forwards_bash_env() -> None:
    forwarded = codex_headless.shell_environment(
        {
            "BASH_ENV": "/opt/hooks/join.sh",
            "AI_TOOL_CGROUP": "/sys/fs/cgroup/demo/tool-commands",
            "API_K" + "EY": "must-not-forward",
        }
    )

    assert forwarded == {
        "BASH_ENV": "/opt/hooks/join.sh",
        "AI_TOOL_CGROUP": "/sys/fs/cgroup/demo/tool-commands",
    }
