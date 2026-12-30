"""Publishing off, the reconcile command, and other hosts' sessions from the ``[session_peers]`` command."""

import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest
from click.testing import CliRunner
from process_wait import scaled
from test_session_registry import state_home as state_home
from test_session_state_publish import git, snapshot
from test_session_state_publish import publishing as publishing
from test_sessions_list_table import LOCAL, _table
from test_sessions_list_table import host as host
from test_sessions_list_table import published as published

from ai_cli import session_launch_state
from ai_cli import session_publish_timer as timer
from ai_cli import session_registry as registry
from ai_cli.main import _cli_group

_REAL_INSTALL_TIMER = session_launch_state.install_timer


def _run(*args, code=0):
    result = CliRunner().invoke(_cli_group, list(args), terminal_width=200)
    assert result.exit_code == code, result.output
    return result.output


def _seen(minutes):
    return str(datetime.now(UTC) - timedelta(minutes=minutes))


def _peer(host_id, name, state, minutes=1, client="claude"):
    return {"host": host_id, "name": name, "client": client, "state": state, "last_seen": _seen(minutes)}


@pytest.fixture
def program(tmp_path):
    """Write a stand-in for the peer command and return the argv that runs it."""

    def write(body):
        path = tmp_path / "peer_command.py"
        path.write_text(body, encoding="utf-8")
        return [sys.executable, str(path)]

    return write


@pytest.fixture
def peers(published, program):
    """A group of this host and two others, with frozen Git snapshots that say both are running."""
    published["machine"]["session_group_members"] = [LOCAL, "host-b", "host-c"]

    def answer(*rows):
        published["session_peers"] = {"command": program(f"print({json.dumps(json.dumps(rows))})")}
        return published

    return answer


def _rows(out):
    return {row["SESSION"]: row for row in _table(out)[1]}


def test_given_fresh_hosts_when_listed_then_their_sessions_and_last_contact_come_from_the_command(peers):
    peers(
        _peer("host-b", "webapp-7", "up"),
        _peer("host-b", "webapp-8", "down", client="agy"),
        _peer("host-b", "webapp-9", "retired"),
        _peer("host-c", "myapp-7", "up", client="codex"),
        _peer("host-z", "elsewhere-1", "up"),
    )

    out = _run("sessions", "list")
    rows = _rows(out)

    assert rows["webapp-7"]["STATUS"] == "running"
    assert rows["webapp-8"]["STATUS"] == "stopped"
    assert rows["webapp-8"]["CLIENT"] == "Antigravity"
    assert rows["myapp-7"]["STATUS"] == "running"
    assert "webapp-9" not in out and "elsewhere-1" not in out
    assert "host-b: last contact 1 minute ago" in out
    assert "c-webapp-1" not in out and "published snapshot" not in out


def test_given_a_host_silent_past_ten_minutes_when_listed_then_its_sessions_are_unknown(peers):
    peers(_peer("host-b", "webapp-7", "up", minutes=11), _peer("host-c", "myapp-7", "up", minutes=9))

    out = _run("sessions", "list")
    rows = _rows(out)

    assert rows["webapp-7"]["STATUS"] == "unknown"
    assert rows["myapp-7"]["STATUS"] == "running"
    assert "host-b: last contact 11 minutes ago; its sessions are unknown" in out


def test_given_a_member_the_command_does_not_report_when_listed_then_it_is_named_unknown(peers):
    peers(_peer("host-b", "webapp-7", "up"))

    assert "host-c: not reported by the peer command; its sessions are unknown" in _run("sessions", "list")


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (None, "could not be run"),
        ("import time; time.sleep(120)", "did not answer within"),
        ("raise SystemExit(3)", "exited with status 3"),
        ("print('not json')", "printed unreadable output"),
        ('print(\'[{"name": "x"}]\')', "printed unreadable output"),
    ],
    ids=["missing", "hangs", "fails", "not-json", "no-host"],
)
def test_given_an_unusable_command_when_listed_then_local_rows_show_and_the_others_are_unknown(
    published, program, tmp_path, body, problem
):
    published["machine"]["session_group_members"] = [LOCAL, "host-b"]
    argv = program(body) if body else [str(tmp_path / "no-such-program")]
    published["session_peers"] = {"command": argv}

    started = time.monotonic()
    out = _run("sessions", "list")

    assert time.monotonic() - started < scaled(5)
    assert "c-myproject-3" in out and "c-webapp-1" not in out
    assert problem in out and "sessions on host-b are unknown" in out


def test_given_fleet_scope_when_listed_then_a_host_outside_the_group_still_comes_from_git(peers):
    cfg = peers(_peer("host-b", "webapp-7", "up"))
    cfg["machine"].update(sessions_list_scope="fleet", session_group_members=[LOCAL, "host-b"])

    out = _run("sessions", "list", "-S", "fleet")

    assert "webapp-7" in out and "c-myapp-1" in out
    assert "host-c: published snapshot from" in out
    assert "c-webapp-1" not in out


@pytest.fixture
def publishing_off(publishing):
    repo, remote, cfg, _ = publishing
    cfg["session_relaunch"]["publish"].update(enabled=False, remote="missing")
    return repo, remote, cfg


def test_given_publishing_off_when_publish_now_runs_then_it_succeeds_without_touching_git(publishing_off):
    _, remote, _ = publishing_off

    out = _run("sessions", "publish", "--now")

    assert "publishing disabled: turned off for this host" in out
    assert not git(remote, "for-each-ref")


def _kill_the_session(monkeypatch):
    from ai_cli import session_reconcile

    monkeypatch.setattr(registry, "_local_session_alive", lambda _name: False)
    monkeypatch.setattr(session_reconcile, "_process_alive", lambda _record: False)
    monkeypatch.setattr(session_reconcile, "START_GRACE_SECONDS", 0)


@pytest.mark.parametrize("args", [[], ["--publish"]], ids=["correction-only", "timer"])
def test_given_publishing_off_and_a_killed_session_when_reconciled_then_the_record_says_exited(
    publishing_off, monkeypatch, args
):
    _, remote, _ = publishing_off
    _kill_the_session(monkeypatch)

    _run("sessions", "reconcile", *args)

    assert registry.load_registry()["sessions"][0]["run_state"] == "exited"
    assert not git(remote, "for-each-ref")


def test_given_publishing_on_when_reconciled_then_only_the_publish_flag_reaches_git(publishing, monkeypatch):
    _, remote, _, _ = publishing
    _kill_the_session(monkeypatch)

    _run("sessions", "reconcile")
    assert not git(remote, "for-each-ref")

    _run("sessions", "reconcile", "--publish")
    assert snapshot(remote)["sessions"]["c-session-1"]["run_state"] == "exited"


def test_given_an_unreachable_remote_when_the_timer_runs_then_the_correction_is_kept_and_it_fails(
    publishing, monkeypatch
):
    _, _, cfg, _ = publishing
    cfg["session_relaunch"]["publish"]["remote"] = "missing"
    _kill_the_session(monkeypatch)

    out = _run("sessions", "reconcile", "--publish", code=1)

    assert "session publication failed" in out
    assert registry.load_registry()["sessions"][0]["run_state"] == "exited"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_given_no_publication_repo_when_the_timer_is_installed_then_it_runs_reconcile(
    state_home, monkeypatch, platform
):
    monkeypatch.setattr(timer.sys, "platform", platform)
    monkeypatch.setattr(timer.os, "getuid", lambda: 1000, raising=False)
    written = {}
    monkeypatch.setattr(timer, "write_unit", lambda path, content: written.update({path.suffix: content}))

    assert timer.manage("install", runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0))

    text = b"".join(written.values())
    assert b"reconcile" in text and b"--publish" in text
    assert b">publish<" not in text and b"sessions publish" not in text


def test_given_no_publication_repo_when_a_session_launches_then_the_timer_install_starts(state_home, monkeypatch):
    started = []
    monkeypatch.setattr(session_launch_state.os, "name", "posix")
    monkeypatch.setattr(session_launch_state.subprocess, "Popen", lambda argv, **_kw: started.append(argv))

    _REAL_INSTALL_TIMER()

    assert started[0][-3:] == ["sessions", "publish-timer", "install"]
