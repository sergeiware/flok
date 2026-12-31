"""A launch with a new name is refused while a stopped session for the repo can be resumed."""

import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401

from ai_cli import config, launch_reporter, session_list_view, session_naming
from ai_cli.canonical_worktrees import register_canonical_worktree
from ai_cli.session_launch import reuse_gate

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

HERE = "box-one"
PEER = "box-two"
CONFIG = {"remote": {"machines": {"two": {"host": "192.0.2.10", "user": "user", "host_id": PEER}}}}


def _row(name, *, host=HERE, status="stopped", client="claude", repo="myproject", cause=""):
    return session_list_view.Row(host, name, status, cause, "", "", client, repo)


def _require(monkeypatch, rows, *, name="", override="", engine="c", dry_run=False, firstmate=False, settings=None):
    monkeypatch.setattr(reuse_gate, "_collect", lambda _config: (rows, [], HERE))
    reuse_gate.require_reuse(
        engine=engine,
        name=name,
        project="myproject",
        project_prefix="MYPROJECT",
        config={**CONFIG, **(settings or {})},
        override=override,
        firstmate=firstmate,
        remote=False,
        dry_run=dry_run,
        reporter=launch_reporter.active(),
    )


def _refused(monkeypatch, capsys, rows, **kwargs):
    with pytest.raises(SystemExit) as stop:
        _require(monkeypatch, rows, **kwargs)
    assert stop.value.code == 1
    return capsys.readouterr().err


@pytest.mark.parametrize(("engine", "client"), [("c", "claude"), ("g", "antigravity"), ("cx", "codex"), ("p", "pi")])
def test_given_a_stopped_session_of_any_client_when_a_new_name_launches_then_it_is_refused(
    monkeypatch, capsys, engine, client
):
    err = _refused(monkeypatch, capsys, [_row("alpha", client=client)], name="beta", engine=engine)

    assert f"ai {engine} alpha -p myproject -r" in err
    assert "--new-session-override" in err


def test_given_a_stopped_peer_session_when_a_new_name_launches_then_the_command_names_the_machine(monkeypatch, capsys):
    monkeypatch.setattr(reuse_gate, "_peer_state", lambda *_: "free")

    err = _refused(monkeypatch, capsys, [_row("alpha", host=PEER)], name="beta")

    assert "ai c alpha -p myproject -r -m two -R" in err


@pytest.mark.parametrize(
    "rows",
    [
        [_row("alpha", status="running")],
        [_row("alpha", repo="otherproject")],
        [_row("alpha", client="codex")],
        [_row("alpha", cause="no local session evidence")],
        [_row("myproject-1")],
        [_row("alpha"), _row("alpha", host=PEER, status="running")],
        [],
    ],
    ids=["active", "other-repo", "other-client", "gone", "numbered", "active-elsewhere", "none"],
)
def test_given_nothing_reusable_when_a_new_name_launches_then_it_continues(monkeypatch, rows):
    _require(monkeypatch, rows, name="beta")


def test_given_an_existing_name_when_it_launches_again_then_it_continues(monkeypatch):
    _require(monkeypatch, [_row("myproject-box-alpha")], name="alpha")


def test_given_numbered_and_named_sessions_when_refused_then_the_numbered_one_is_only_listed_for_retirement(
    monkeypatch, capsys
):
    err = _refused(monkeypatch, capsys, [_row("alpha"), _row("myproject-1")])

    assert "ai c myproject-1" not in err
    assert "retire them: myproject-1" in err


@pytest.mark.parametrize("peer", ["busy", "unreachable"])
def test_given_only_an_unavailable_peer_holds_sessions_when_launching_then_it_continues_and_says_so(
    monkeypatch, capsys, peer
):
    monkeypatch.setattr(reuse_gate, "_peer_state", lambda *_: peer)

    _require(monkeypatch, [_row("alpha", host=PEER)], name="beta")

    assert "do not block" in capsys.readouterr().err


@pytest.mark.parametrize(("code", "state"), [(0, "free"), (2, "busy"), (255, "unreachable")])
def test_given_the_peer_probe_exit_status_when_read_then_it_maps_to_the_peer_state(monkeypatch, code, state):
    seen = []

    def probe(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, code)

    monkeypatch.setattr(reuse_gate.shutil, "which", lambda _name: "ssh")
    monkeypatch.setattr(reuse_gate.subprocess, "run", probe)

    assert reuse_gate._peer_state({**CONFIG, "sessions_reuse": {"busy_command": "check"}}, "two") == state
    assert seen[0][-2:] == ["user@192.0.2.10", "bash -l -c check"]


def test_given_an_override_reason_when_launching_then_it_continues_and_the_reason_is_recorded(monkeypatch):
    _require(monkeypatch, [_row("alpha")], name="beta", override="the owner authorized it")

    log = config.get_xdg_state_home() / reuse_gate.OVERRIDE_LOG
    entry = json.loads(log.read_text().splitlines()[-1])
    assert entry["reason"] == "the owner authorized it"
    assert entry["offered"] == ["alpha"]


def test_given_a_blank_override_when_launching_then_it_is_refused(monkeypatch, capsys):
    _refused(monkeypatch, capsys, [_row("alpha")], override="   ")


def test_given_a_dry_run_with_an_override_when_launching_then_nothing_is_recorded(monkeypatch):
    log = config.get_xdg_state_home() / reuse_gate.OVERRIDE_LOG
    log.unlink(missing_ok=True)

    _require(monkeypatch, [_row("alpha")], override="testing", dry_run=True)

    assert not log.exists()


def test_given_a_renamed_session_when_its_old_name_launches_then_it_continues(monkeypatch):
    monkeypatch.setattr(reuse_gate, "_renamed_to", lambda _name: ["myproject-box-alpha"])

    _require(monkeypatch, [_row("myproject-box-alpha")], name="1")


def _unlisted(monkeypatch):
    def fail(_config):
        raise OSError("no list")

    monkeypatch.setattr(reuse_gate, "_collect", fail)


def _launch_unlisted(override):
    reuse_gate.require_reuse(
        engine="c",
        name="beta",
        project="myproject",
        project_prefix="MYPROJECT",
        config=CONFIG,
        override=override,
        firstmate=False,
        remote=False,
        dry_run=False,
        reporter=launch_reporter.active(),
    )


def test_given_the_sessions_cannot_be_listed_when_a_new_name_launches_then_it_is_refused_with_the_bypass(
    monkeypatch, capsys
):
    _unlisted(monkeypatch)

    with pytest.raises(SystemExit) as stop:
        _launch_unlisted("")

    assert stop.value.code == 1
    err = capsys.readouterr().err
    assert "cannot be listed (OSError)" in err
    assert "--new-session-override" in err


def test_given_the_sessions_cannot_be_listed_when_launching_with_a_reason_then_it_is_recorded(monkeypatch):
    _unlisted(monkeypatch)

    _launch_unlisted("bug 12: the list fails")

    log = config.get_xdg_state_home() / reuse_gate.OVERRIDE_LOG
    entry = json.loads(log.read_text().splitlines()[-1])
    assert entry["reason"] == "bug 12: the list fails"
    assert entry["offered"] == []


APPROVING = {
    "sessions_reuse": {
        "approval_command": [
            sys.executable,
            "-c",
            "import sys; raise SystemExit(sys.argv[1] != '--task' or len(sys.argv) != 3)",
        ]
    }
}


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(reuse_gate._slug_gate, "parent_agent", lambda: "claude")


def _command_and_why(err):
    lines = err.splitlines()
    at = next(index for index, line in enumerate(lines) if "Run that." in line)
    return lines[at - 1], lines[at]


def test_given_a_refusal_when_printed_then_the_first_line_is_the_resume_command(monkeypatch, capsys, agent):
    first, second = _command_and_why(_refused(monkeypatch, capsys, [_row("alpha")], name="beta"))

    assert first == "ai c alpha -p myproject -r --detached"
    assert second.endswith("Run that. A new session needs the owner's own words asking for a NEW one.")


def test_given_an_agent_refusal_when_printed_then_it_offers_no_bypass_and_no_excuse(monkeypatch, capsys, agent):
    err = _refused(monkeypatch, capsys, [_row("alpha")], name="beta")

    assert "-O" not in err
    assert "new-session-override" not in err
    assert "fits this work" not in err


def test_given_only_a_running_session_when_an_agent_launches_then_it_is_offered_the_way_to_send_it_work(
    monkeypatch, capsys, agent
):
    err = _refused(monkeypatch, capsys, [_row("alpha", status="running")], name="beta")

    assert _command_and_why(err)[0] == "ai locate-session alpha"


def test_given_several_sessions_when_an_agent_is_refused_then_the_stopped_local_latest_one_comes_first(
    monkeypatch, capsys, agent
):
    monkeypatch.setattr(reuse_gate, "_peer_state", lambda *_: "busy")
    rows = [
        _row("live", status="running"),
        _row("far", host=PEER),
        replace(_row("old"), changed="2026-01-01T00:00:00Z"),
        replace(_row("new"), changed="2026-02-01T00:00:00Z"),
    ]

    err = _refused(monkeypatch, capsys, rows, name="beta")

    assert re.findall(r"ai (?:c|locate-session) (\S+)", err) == ["new", "old", "far", "live"]


def test_given_no_approval_command_when_an_agent_overrides_then_it_is_refused(monkeypatch, capsys, agent):
    err = _refused(monkeypatch, capsys, [_row("alpha")], override="TASK-1")

    assert "approval_command is not set" in err


def test_given_an_approved_task_when_an_agent_overrides_then_it_continues_once(monkeypatch, capsys, agent):
    _require(monkeypatch, [_row("alpha")], name="beta", override="TASK-7", settings=APPROVING)

    log = config.get_xdg_state_home() / reuse_gate.OVERRIDE_LOG
    assert json.loads(log.read_text().splitlines()[-1])["task"] == "TASK-7"
    err = _refused(monkeypatch, capsys, [_row("alpha")], name="gamma", override="TASK-7", settings=APPROVING)
    assert "already allowed one new session" in err


def test_given_every_resume_failed_when_an_agent_launches_then_it_continues(monkeypatch, agent):
    reuse_gate.record_resume("c", "alpha", "the restore failed")

    _require(monkeypatch, [_row("alpha")], name="beta")


def test_given_a_failed_resume_that_later_worked_when_an_agent_launches_then_it_is_refused(monkeypatch, capsys, agent):
    reuse_gate.record_resume("c", "alpha", "the restore failed")
    reuse_gate.record_resume("c", "alpha", "")

    _refused(monkeypatch, capsys, [_row("alpha")], name="beta")


def _ai(repo, *args, launcher_prefix=()):
    launcher = Path(sys.executable).with_name("ai.exe" if sys.platform == "win32" else "ai")
    env = {key: value for key, value in os.environ.items() if key != "AI_CLI_SESSION_NAMES"}
    run = subprocess.run(
        [*launcher_prefix, str(launcher), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return run.returncode, run.stdout + run.stderr


@pytest.fixture
def stopped_session(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_HOST", "test-host")
    aliases = config.get_xdg_config_home() / session_naming.ALIAS_FILENAME
    aliases.parent.mkdir(parents=True, exist_ok=True)
    aliases.write_text('[aliases]\ntest-host = "box"\n', encoding="utf-8")
    repo = tmp_path / "myproject"
    checkout = repo / ".worktrees" / "alpha"
    commit = ["-c", "user.name=user", "-c", "user.email=user@example.com", "commit", "-q", "--allow-empty"]
    for argv in (
        ["git", "init", "-q", str(repo)],
        ["git", "-C", str(repo), *commit, "-m", "start"],
        ["git", "-C", str(repo), "worktree", "add", "-q", str(checkout)],
    ):
        subprocess.run(argv, check=True)
    code, output = _ai(repo, "register", "-p", str(repo), "-x", "myp")
    assert code == 0, output
    register_canonical_worktree(checkout, engine="claude", session_name="alpha")
    return repo


def test_given_a_stopped_session_when_the_command_launches_a_new_name_then_it_refuses(stopped_session):
    code, output = _ai(stopped_session, "c", "-N", "zoe", "-d")

    assert code == 1, output
    assert "ai c alpha -p myp -r" in output


def test_given_a_refused_agent_when_it_repeats_the_command_claiming_authority_then_it_is_refused_again(
    stopped_session, tmp_path
):
    client = tmp_path / "claude"
    client.write_text("import subprocess, sys\nraise SystemExit(subprocess.run(sys.argv[1:]).returncode)\n")
    agent = (sys.executable, str(client))
    launch = ("c", "-N", "zoe", "-d")

    first, _ = _ai(stopped_session, *launch, launcher_prefix=agent)
    code, output = _ai(
        stopped_session, *launch, "-O", "the owner authorized a new session: build it", launcher_prefix=agent
    )

    assert (first, code) == (1, 1), output
    assert "plan:" not in output
    lines = output.splitlines()
    refused = next(index for index, line in enumerate(lines) if "Run that." in line)
    assert lines[refused - 1] == "ai c alpha -p myp -r --detached"


def test_given_a_session_on_a_host_not_heard_from_when_a_new_name_launches_then_it_is_not_offered(monkeypatch):
    from ai_cli import session_peers

    _require(monkeypatch, [_row("c-myproject-api", host=PEER, status="unknown", cause=session_peers.UNREADABLE_CAUSE)])
