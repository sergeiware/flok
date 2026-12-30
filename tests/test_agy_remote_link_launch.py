"""Unit tests for Antigravity remote-control default, registry link lifecycle, and --links view."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from ai_cli import launch_permissions, session_commands, session_list_view, session_registry


def test_agy_remote_control_defaults_to_on() -> None:
    resolved = launch_permissions.resolve_launch_permissions("g", {"machine": {"host_id": "test-host"}})
    rc_opt = next(opt for opt in resolved.agy_options if opt.name == "remote_control")
    assert rc_opt.value is True
    assert rc_opt.passed is True
    assert "--remote-control" in resolved.agy_extra_args()


def test_agy_remote_control_can_be_disabled_by_override_or_config() -> None:
    overridden = launch_permissions.resolve_launch_permissions(
        "g",
        {"machine": {"host_id": "test-host"}},
        agy_overrides=launch_permissions.AgyLaunchOverrides.from_cli(remote_control="off"),
    )
    assert "--remote-control" not in overridden.agy_extra_args()

    configured = launch_permissions.resolve_launch_permissions(
        "g",
        {"machine": {"host_id": "test-host"}, "agy": {"remote_control": False}},
    )
    assert "--remote-control" not in configured.agy_extra_args()


def test_session_registry_preserves_remote_url_on_relaunch_and_clears_on_exit(tmp_path: Path, monkeypatch) -> None:
    reg_path = tmp_path / "iterm2-sessions.json"
    monkeypatch.setattr(session_registry, "registry_path", lambda: reg_path)
    cfg = {
        "enabled": True,
        "tracking": {
            "enabled": True,
            "include_local": True,
            "include_remote": True,
            "include": [],
            "exclude": [],
        },
    }
    first = session_registry.record_launch(
        kind="local",
        name="g-demo-worker",
        relaunch_argv=["ai", "g", "1"],
        cwd=str(tmp_path),
        remote=None,
        tty="",
        iterm_session_id=None,
        launcher_pid=1001,
        config=cfg,
    )
    assert first is not None

    doc = json.loads(reg_path.read_text(encoding="utf-8"))
    doc["sessions"][0]["remote_url"] = "https://antigravity.google.com/remote?p=demo"
    doc["sessions"][0]["remote_url_read_at"] = "2026-12-27T21:00:00Z"
    reg_path.write_text(json.dumps(doc), encoding="utf-8")

    relaunched = session_registry.record_launch(
        kind="local",
        name="g-demo-worker",
        relaunch_argv=["ai", "g", "1"],
        cwd=str(tmp_path),
        remote=None,
        tty="",
        iterm_session_id=None,
        launcher_pid=1002,
        config=cfg,
    )
    assert relaunched is not None
    assert relaunched.get("remote_url") == "https://antigravity.google.com/remote?p=demo"
    assert relaunched.get("remote_url_read_at") == "2026-12-27T21:00:00Z"

    session_registry.record_exit(
        "g-demo-worker",
        cause="manual_exit",
        evidence={"source": "test"},
    )
    after_exit = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "remote_url" not in after_exit["sessions"][0]
    assert "remote_url_read_at" not in after_exit["sessions"][0]


def test_sessions_list_links_shows_only_active_sessions_with_link_column(monkeypatch) -> None:
    rows = [
        session_list_view.Row(
            host="demo-host",
            name="g-demo-worker",
            status="running",
            cause="",
            changed="2026-12-27T21:00:00Z",
            relaunch="auto",
            client_id="antigravity",
            link="https://antigravity.google.com/remote?p=demo",
        ),
        session_list_view.Row(
            host="demo-host",
            name="g-exited-worker",
            status="exited",
            cause="manual_exit",
            changed="2026-12-27T20:00:00Z",
            relaunch="never",
            client_id="antigravity",
            link="",
        ),
    ]
    monkeypatch.setattr(session_commands.session_reconcile, "reconcile", lambda: None)
    monkeypatch.setattr(session_commands.session_reconcile, "age_out", lambda: None)
    monkeypatch.setattr(session_commands.registry, "load_registry", lambda: {"schema": 2, "sessions": []})
    monkeypatch.setattr(session_commands, "runtime_session_records", lambda _doc: ([], []))
    monkeypatch.setattr(
        session_commands,
        "collect_session_rows",
        lambda _cfg, _view, _doc, _rt, _recs, _scope: (rows, [], "demo-host"),
    )
    monkeypatch.setattr(
        session_commands.config,
        "load_config",
        lambda read_only=True: {"machine": {"host_id": "demo-host", "profile_class": "personal"}},
    )

    runner = CliRunner()
    result = runner.invoke(session_commands.list_sessions, ["--links"])
    assert result.exit_code == 0, result.output
    assert "g-demo-worker" in result.output
    assert "https://antigravity.google.com/remote?p=demo" in result.output
    assert "g-exited-worker" not in result.output
