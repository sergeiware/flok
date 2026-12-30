"""Regression tests: launcher-composed firstmate labels must not trip alias_guard."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock

import pytest
from conftest import CHIEF_PROJECT, with_environment_config
from conftest import run_cli as _run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli.launch_reporter import LaunchReporter
from ai_cli.session_launch import alias_guard, identity
from ai_cli.session_launch import remote as launch_remote

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")


def _fm_config() -> dict:
    cfg = with_environment_config()
    cfg["firstmate"]["session_name"] = "fm"
    cfg["firstmate"]["retired_session_names"] = ["chief"]
    return cfg


@pytest.fixture
def fm_alias_env(tmp_path, monkeypatch):
    """Configure ``fm`` as BOTH ``[firstmate] session_name`` and a registered repo alias."""
    cfg = _fm_config()
    monkeypatch.setattr("ai_cli.config.load_config", lambda *_a, **_kw: cfg)
    monkeypatch.chdir(tmp_path)
    projects = tmp_path / "projects"
    (projects / CHIEF_PROJECT).mkdir(parents=True)
    monkeypatch.setattr("ai_cli.config._find_project_dir", lambda name, _home=None: projects / name)
    monkeypatch.setattr(
        "ai_cli.config.get_project_aliases",
        lambda **_kw: {"hub": CHIEF_PROJECT, "fm": "fm-repo"},
    )
    monkeypatch.setattr(
        "ai_cli.config.registered_project_names",
        lambda: {"hub": CHIEF_PROJECT, "fm": "fm-repo"},
    )

    def prefix_for(name):
        from ai_cli.config import ProjectPrefixError

        if name in ("hub", CHIEF_PROJECT):
            return "hub"
        if name in ("fm", "fm-repo"):
            return "fm"
        raise ProjectPrefixError(f"Unknown project {name!r}")

    monkeypatch.setattr("ai_cli.config.resolve_project_prefix_by_name", prefix_for)
    return cfg


def test_given_remote_firstmate_launch_when_session_name_matches_repo_alias_then_allocation_is_not_refused(
    fm_alias_env, monkeypatch
):
    """Remote ``ai c ada -p hub -R -F`` composes ``fm-ada``; when ``fm`` is also a repo alias,
    ``_request_remote_session_allocation`` must allow it and invoke the remote allocator."""
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        payload = json.dumps({"session_id": "c-r-hub-box-fm-ada", "ai_name": "hub-box-fm-ada"})
        return subprocess.CompletedProcess(cmd, 0, payload + "\n", "")

    monkeypatch.setattr(launch_remote.subprocess, "run", fake_run)

    session_id, ai_name = launch_remote._request_remote_session_allocation(
        ["ssh", "host-2"],
        "c",
        "hub",
        "fm-ada",
        "/bin/bash",
        ["--project", CHIEF_PROJECT, "--firstmate"],
    )

    assert session_id == "c-r-hub-box-fm-ada"
    assert ai_name == "hub-box-fm-ada"
    assert len(calls) == 1


def test_given_remote_firstmate_launch_when_user_typed_repo_alias_then_refuses_with_typed_name_not_fm(
    fm_alias_env, capsys
):
    """Remote ``ai c hub-ada -p hub -R -F`` composes ``fm-hub-ada``; the guard must still
    refuse the typed alias ``hub`` and must never blame or suggest ``fm``."""
    with pytest.raises(SystemExit) as exc:
        launch_remote._request_remote_session_allocation(
            ["ssh", "host-2"],
            "c",
            "hub",
            "fm-hub-ada",
            "/bin/bash",
            ["--project", CHIEF_PROJECT, "--firstmate"],
        )

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "'hub-ada' contains the repo alias 'hub'" in err
    assert "ai c -p hub" in err
    assert "'fm-hub-ada'" not in err
    assert "ai c -p fm" not in err


def test_given_non_firstmate_remote_launch_when_user_typed_fm_alias_then_still_refused(fm_alias_env, capsys):
    """Without ``--firstmate``, a typed ``fm-ada`` is a real repo alias in NAME and must refuse."""
    with pytest.raises(SystemExit) as exc:
        launch_remote._request_remote_session_allocation(
            ["ssh", "host-2"],
            "c",
            "hub",
            "fm-ada",
            "/bin/bash",
            ["--project", CHIEF_PROJECT],
        )

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "'fm-ada' contains the repo alias 'fm'" in err
    assert "ai c -p fm" in err


def test_given_firstmate_remote_launch_with_custom_name_fm_when_allocated_then_still_refused(fm_alias_env, capsys):
    """An explicit ``--name fm`` was typed by the user and must still be refused."""
    with pytest.raises(SystemExit) as exc:
        launch_remote._request_remote_session_allocation(
            ["ssh", "host-2"],
            "c",
            "hub",
            "fm",
            "/bin/bash",
            ["--name", "fm", "--project", CHIEF_PROJECT, "--firstmate"],
        )

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "'fm' contains the repo alias 'fm'" in err


def test_given_local_firstmate_alias_checks_when_fm_matches_repo_alias_then_composed_and_qualified_names_pass(
    fm_alias_env,
):
    """Both ``fm-ada`` and a full qualified ``hub-box-fm-ada`` pass on the local ``-F`` path."""
    reporter = LaunchReporter()
    identity._refuse_alias_names("c", None, "fm-ada", False, reporter, "hub", "box", firstmate=True)
    identity._refuse_alias_names("c", None, "hub-box-fm-ada", False, reporter, "hub", "box", firstmate=True)
    alias_guard.refuse_alias_name("c", "fm-ada", reporter, "hub", host_alias="box", firstmate=True)
    alias_guard.refuse_alias_name("c", "hub-box-fm-ada", reporter, "hub", host_alias="box", firstmate=True)


def test_given_remote_firstmate_cli_when_launched_with_first_name_then_reaches_remote_handoff(
    fm_alias_env, monkeypatch
):
    """End-to-end CLI boundary: ``ai c ada -p hub -R -F`` does not trip the alias guard."""
    monkeypatch.setenv("AI_CLI_SKIP_AUTO_UPDATE", "1")
    monkeypatch.setattr("ai_cli.session_cli.services._ensure_dolt_server", MagicMock())
    monkeypatch.setattr("ai_cli.firstmate._known_names", lambda: frozenset({"ada"}))
    monkeypatch.setattr("ai_cli.session_launch.remote._resolve_remote_shell", lambda *_a, **_kw: "/bin/bash")
    monkeypatch.setattr("ai_cli.session_launch.remote._update_remote_ai_cli", lambda *_a, **_kw: (True, "up to date"))
    monkeypatch.setattr(
        "ai_cli.session_launch.remote._resolve_remote_project", lambda *_a, **_kw: (CHIEF_PROJECT, "hub")
    )
    monkeypatch.setattr("ai_cli.iterm2._assign_iterm2_color_slot", MagicMock(return_value=None))
    monkeypatch.setattr("ai_cli.iterm2._emit_iterm2_profile_setup", MagicMock())

    payload = json.dumps({"session_id": "c-r-hub-box-fm-ada", "ai_name": "hub-box-fm-ada"})
    allocated = MagicMock(return_value=subprocess.CompletedProcess(["ssh"], 0, payload + "\n", ""))
    monkeypatch.setattr(launch_remote.subprocess, "run", allocated)
    handoff = MagicMock(return_value=0)
    monkeypatch.setattr("ai_cli.transport.run_ssh_with_reconnect", handoff)

    cfg = {
        **fm_alias_env,
        "remote": {"host": "192.0.2.10", "user": "user", "port": 22, "transport": "ssh"},
    }
    code, out, err = _run_cli(["ai", "c", "ada", "-p", "hub", "-R", "-F"], config=cfg)

    assert "contains the repo alias 'fm'" not in err, out + err
    assert code == 0, out + err
    assert allocated.called
    assert handoff.called
