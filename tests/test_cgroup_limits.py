"""Cross-platform tests for per-session cgroup resource limits config and script rendering."""

import os
from pathlib import Path

import pytest

from ai_cli import config, session_script


def test_given_valid_cgroup_table_when_parsed_then_systemd_properties_match():
    limits = config.parse_session_cgroup_limits(
        {
            "memory_high": "8G",
            "memory_max": "12G",
            "memory_swap_max": "0",
            "tasks_max": 512,
            "cpu_quota": "200%",
        }
    )

    assert not limits.is_empty()
    assert limits.systemd_properties() == [
        "MemoryAccounting=yes",
        "MemoryHigh=8G",
        "MemoryMax=12G",
        "MemorySwapMax=0",
        "TasksAccounting=yes",
        "TasksMax=512",
        "CPUAccounting=yes",
        "CPUQuota=200%",
    ]


def test_given_empty_cgroup_table_when_parsed_then_no_properties_are_emitted():
    limits = config.parse_session_cgroup_limits({})

    assert limits.is_empty()
    assert limits.systemd_properties() == []


@pytest.mark.parametrize(
    ("table", "match"),
    [
        ({"unknown_key": "1G"}, "unknown key"),
        ({"memory_high": "8GB"}, "must be a size"),
        ({"memory_high": 8192}, "must be a size string"),
        ({"memory_high": "12G", "memory_max": "12G"}, "strictly below"),
        ({"memory_high": "16G", "memory_max": "12G"}, "strictly below"),
        ({"memory_swap_max": "-1G"}, "must be '0' or a size"),
        ({"tasks_max": True}, "positive integer"),
        ({"tasks_max": 0}, "positive integer"),
        ({"tasks_max": -5}, "positive integer"),
        ({"cpu_quota": "0%"}, "positive percentage"),
        ({"cpu_quota": "200"}, "positive percentage"),
    ],
)
def test_given_invalid_cgroup_table_when_parsed_then_value_error_is_raised(table, match):
    with pytest.raises(ValueError, match=match):
        config.parse_session_cgroup_limits(table)


def test_given_config_file_with_cgroup_limits_when_read_then_limits_are_returned(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[session.cgroup]\nmemory_high = "4G"\nmemory_swap_max = "1G"\ntasks_max = 256\n',
        encoding="utf-8",
    )

    limits = config.session_cgroup_limits(cfg)

    assert limits == config.SessionCgroupLimits(memory_high="4G", memory_swap_max="1G", tasks_max=256)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "[session]\nauto_restart = true\n",
        "not valid toml = [",
    ],
)
def test_given_missing_or_unreadable_cgroup_config_when_read_then_empty_limits_returned(tmp_path: Path, body: str):
    cfg = tmp_path / "config.toml"
    if body:
        cfg.write_text(body, encoding="utf-8")

    assert config.session_cgroup_limits(cfg).is_empty()


def test_given_invalid_cgroup_table_in_config_when_read_then_warning_names_bad_key_and_returns_empty(
    tmp_path: Path, capsys
):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[session.cgroup]\nmemory_high = "invalid"\n', encoding="utf-8")

    assert config.session_cgroup_limits(cfg).is_empty()
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "session.cgroup.memory_high" in combined
    assert "cgroup resource limits were skipped" in combined


def test_given_non_table_cgroup_value_in_config_when_read_then_warning_is_emitted(tmp_path: Path, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[session]\ncgroup = "8G"\n', encoding="utf-8")

    assert config.session_cgroup_limits(cfg).is_empty()
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "session.cgroup must be a table" in combined


def test_given_linux_script_with_cgroup_limits_when_rendered_then_slice_properties_are_applied(
    monkeypatch,
):
    cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-cli-utils" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        '[session.cgroup]\nmemory_high = "8G"\nmemory_max = "12G"\nmemory_swap_max = "0"\ntasks_max = 512\ncpu_quota = "200%"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(session_script.sys, "platform", "linux")
    monkeypatch.setattr(session_script, "_native_windows_launcher", lambda: False)

    script = session_script.get_engine_script(
        engine="c",
        ai_name="session-1",
        session="c-session-1",
        prefix="c-myproject-",
        project_prefix="myproject",
    )

    assert "systemctl --user set-property --runtime --" in script
    assert "MemoryAccounting=yes MemoryHigh=8G MemoryMax=12G MemorySwapMax=0" in script
    assert "TasksAccounting=yes TasksMax=512 CPUAccounting=yes CPUQuota=200%" in script
    assert "systemctl could not apply cgroup limits to" in script


def test_given_linux_script_without_cgroup_limits_when_rendered_then_no_set_property_is_emitted(
    monkeypatch,
):
    monkeypatch.setattr(session_script.sys, "platform", "linux")
    monkeypatch.setattr(session_script, "_native_windows_launcher", lambda: False)

    script = session_script.get_engine_script(
        engine="c",
        ai_name="session-1",
        session="c-session-1",
        prefix="c-myproject-",
        project_prefix="myproject",
    )

    assert "systemd-run" in script
    assert "set-property" not in script


def test_given_non_linux_with_cgroup_limits_when_rendered_then_no_cgroup_commands_are_emitted(
    monkeypatch,
):
    cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-cli-utils" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('[session.cgroup]\nmemory_high = "8G"\n', encoding="utf-8")
    monkeypatch.setattr(session_script.sys, "platform", "darwin")
    monkeypatch.setattr(session_script, "_native_windows_launcher", lambda: False)

    script = session_script.get_engine_script(
        engine="c",
        ai_name="session-1",
        session="c-session-1",
        prefix="c-myproject-",
        project_prefix="myproject",
    )

    assert "systemd-run" not in script
    assert "set-property" not in script
