"""Session lookup contracts through the public commands with an offline T3 executable."""

import json
import os
import shutil

import pytest
from click.testing import CliRunner
from launch_naming import FIRST_NAME, record_stopped_session
from name_fleet import FLOW_BACKEND
from test_t3_frontend import launch
from test_t3_frontend import world as world

from ai_cli import session_launch_state, session_registry, t3
from ai_cli.main import _cli_group

pytestmark = [FLOW_BACKEND, pytest.mark.usefixtures("registry_backend")]


@pytest.mark.parametrize("command", ["locate", "list", "table"])
@pytest.mark.parametrize(
    "case",
    [
        "stored",
        "renamed",
        "legacy",
        "catalog",
        "other-project",
        "ambiguous",
        "settled",
        "unreadable",
        "timeout",
        "missing",
        "replaced",
    ],
)
def test_given_t3_launch_when_looking_up_then_frontend_evidence_owns_result(world, monkeypatch, command, case):
    started = launch("cx", "task", "--model", "test-model")
    assert started.exit_code == 0, started.output
    path = session_registry.registry_path()
    doc = session_registry.load_registry()
    assert len(doc["sessions"]) == 1
    record = doc["sessions"][0]
    assert record["t3_thread_id"] == "thread-1"
    if case in ("stored", "unreadable", "missing", "timeout"):
        monkeypatch.setattr("psutil.process_iter", lambda *args, **kwargs: iter(()))
        monkeypatch.setattr("ai_cli.tmux_binary.discover_sockets", list)
        record.update(
            run_state="running",
            launched_at="2000-01-01T00:00:00Z",
            refreshed_at="2000-01-01T00:00:00Z",
            changed_at="2000-01-01T00:00:00Z",
        )
        path.write_text(json.dumps(doc))
    threads_path = world.bin / "threads.json"
    threads = json.loads(threads_path.read_text())
    worktree = str(world.fleet.repo / ".worktrees" / "thread-worktree")
    threads[0]["worktreePath"] = worktree
    if case in ("legacy", "other-project", "ambiguous", "replaced"):
        record.pop("t3_thread_id")
        record.pop("frontend")
        path.write_text(json.dumps(doc))
    if case == "catalog":
        doc["sessions"] = []
        path.write_text(json.dumps(doc))
    if case == "renamed":
        threads[0]["title"] = "renamed-session"
    if case == "other-project":
        other = world.fleet.projects / "myapp"
        other.mkdir()
        world.cfg["project_registry"][str(other)] = {"prefix": "myapp"}
        threads.append({**threads[0], "threadId": "thread-2", "project": str(other)})
    if case == "ambiguous":
        threads.append({**threads[0], "threadId": "thread-2"})
    if case == "replaced":
        threads.append({**threads[0], "threadId": "thread-0", "settledAt": "2026-01-01T00:00:00Z"})
    if case == "settled":
        threads[0]["settledAt"] = "2026-01-01T00:00:00Z"
    threads_path.write_text(json.dumps(threads))
    if case == "timeout":
        import subprocess

        run = subprocess.run

        def timed_out(args, **kwargs):
            if str(args[0]).lower() == str(world.binary).lower():
                assert kwargs["timeout"] == 2
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return run(args, **kwargs)

        monkeypatch.setattr(subprocess, "run", timed_out)
    if case == "unreadable":
        monkeypatch.setenv("TEST_T3_MODE", "unreadable")
    if case == "missing":
        world.cfg["codex"].pop("frontend")
        world.cfg["claude"].pop("frontend")
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name: None if name == "t3" else which(name))
    args = ["locate-session", FIRST_NAME, "-j"] if command == "locate" else ["sessions", "list"]
    args += ["-S", "host"] if command == "table" else (["-j"] if command == "list" else [])
    result = CliRunner().invoke(_cli_group, args)
    assert result.exit_code == 0, result.output + repr(result.exception)
    if case in ("stored", "unreadable", "missing", "timeout"):
        retained = session_registry.load_registry()["sessions"]
        assert len(retained) == 1 and retained[0]["run_state"] == "running"
    if case == "ambiguous":
        assert "ambiguous" in result.output.lower()
        return
    if command == "table":
        assert "T3" in result.output
        assert "Codex" not in result.output
        assert "t3 thread send thread-1" in result.output or case in ("unreadable", "timeout", "missing")
        assert worktree in result.output or case in ("settled", "unreadable", "timeout", "missing")
        return
    data = json.loads(result.stdout)
    row = data["local"] if command == "locate" else data[0]
    if command == "list":
        assert len(data) == (2 if case == "other-project" else 1)
    elif case == "other-project":
        assert len(data["t3"]) == 1
    status = row["state"] if command == "locate" else row["run_state"]
    assert status == (
        "unknown" if case in ("unreadable", "timeout", "missing") else "settled" if case == "settled" else "running"
    )
    assert "gone" not in result.stdout
    if case in ("unreadable", "timeout", "missing"):
        assert "T3 cannot be read" in result.output
    else:
        assert row["worktree"] == (None if case == "settled" else worktree)
        reach = data["reach"] if command == "locate" else row
        assert reach["send"] == 't3 thread send thread-1 "text"'
        assert "thread-1" in result.stdout


@pytest.mark.parametrize(
    "command",
    [
        ["locate-session", FIRST_NAME],
        ["locate-session", FIRST_NAME, "-j"],
        ["sessions", "list", "-S", "host"],
        ["sessions", "list", "-j"],
    ],
)
def test_given_terminal_session_when_reading_then_output_is_unchanged_by_t3_availability(world, monkeypatch, command):
    started = launch("cx", "task", "--model", "test-model")
    assert started.exit_code == 0, started.output
    doc = session_registry.load_registry()
    name = doc["sessions"][0]["name"]
    record_stopped_session(name)
    (world.bin / "threads.json").write_text("[]")
    monkeypatch.setenv("TEST_T3_MODE", "unknown")
    before = CliRunner().invoke(_cli_group, command)
    world.cfg["codex"].pop("frontend")
    world.cfg["claude"].pop("frontend")
    import shutil

    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "t3" else which(name))
    after = CliRunner().invoke(_cli_group, command)
    assert before.exit_code == after.exit_code == 0
    assert before.output == after.output


def test_given_saved_launch_when_reused_then_record_inode_and_mtime_are_unchanged(world):
    """Protect the registry no-write invariant without admission reservation events."""
    first = launch("cx", "task", "--model", "test-model")
    assert first.exit_code == 0, first.output
    record = session_registry.load_registry()["sessions"][0]
    thread = json.loads((world.bin / "threads.json").read_text())[0]
    path = session_registry.registry_path()
    earlier = path.stat().st_mtime_ns - 10**9
    os.utime(path, ns=(earlier, earlier))
    before = path.stat()
    for _ in range(2):
        t3.record_launch(record["name"], world.fleet.repo, thread)
        after = path.stat()
        assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    path.write_text(path.read_text())
    control = path.stat()
    assert (before.st_ino, before.st_mtime_ns) != (control.st_ino, control.st_mtime_ns)


@pytest.mark.parametrize("thread", ["removed", "open", "settled"])
@pytest.mark.parametrize("command", [["locate-session", FIRST_NAME, "-j"], ["sessions", "list", "-j"]])
def test_given_t3_launch_when_terminal_override_then_terminal_record_owns_lookup(world, command, thread):
    """Drive launch registration directly to avoid executing an interactive terminal agent."""
    started = launch("cx", "task", "--model", "test-model")
    assert started.exit_code == 0, started.output
    session_launch_state.register_launch(
        session_registry.load_registry()["sessions"][0]["name"],
        engine="cx",
        cwd=world.fleet.repo,
        project="myrepo",
        options={"bare": True},
        extra_args=[],
        new_start=True,
    )
    record = session_registry.load_registry()["sessions"][0]
    assert "frontend" not in record and "t3_thread_id" not in record
    threads_path = world.bin / "threads.json"
    threads = json.loads(threads_path.read_text())
    if thread == "removed":
        threads = []
    if thread == "settled":
        threads[0]["settledAt"] = "2026-01-01T00:00:00Z"
    threads_path.write_text(json.dumps(threads))
    result = CliRunner().invoke(_cli_group, command)
    assert result.exit_code == 0, result.output + repr(result.exception)
    data = json.loads(result.stdout)
    if command[0] == "locate-session":
        assert data["local"].get("frontend") != "t3"
    else:
        terminal = [row for row in data if row.get("frontend") != "t3"]
        assert [row["name"] for row in terminal] == [record["name"]]
        assert len(data) == (1 if thread == "removed" else 2)


@pytest.mark.parametrize("command", [["locate-session", FIRST_NAME], ["sessions", "list", "-S", "host"]])
def test_given_saved_t3_launch_when_executing_cli_then_terminal_output_uses_one_frontend(world, command):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from ai_cli import config

    started = launch("cx", "task", "--model", "test-model")
    assert started.exit_code == 0, started.output
    path = Path(config.config_file_text())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[machine]\nhost_id = "box-one"\nos_type = "linux"\n'
        f"[project]\nprojects_dir = {json.dumps(str(world.fleet.projects))}\n"
        '[codex]\nfrontend = "t3"\n[claude]\nfrontend = "t3"\n'
        f'[project_registry.{json.dumps(str(world.fleet.repo))}]\nprefix = "myrepo"\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "ai_cli.main", *command],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        start_new_session=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "T3" in result.stdout and "Codex" not in result.stdout
    assert 't3 thread send thread-1 "text"' in result.stdout
    assert "gone" not in result.stdout and "transcript" not in result.stdout


def test_given_unreadable_thread_folder_when_locating_then_folder_is_unknown_not_the_project(world, monkeypatch):
    assert launch("cx", "task", "--model", "test-model").exit_code == 0
    monkeypatch.setenv("TEST_T3_MODE", "folder-unreadable")
    result = CliRunner().invoke(_cli_group, ["locate-session", FIRST_NAME, "-j"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["local"]["worktree"] is None
    assert "folder is unknown" in result.output


@pytest.mark.parametrize("tmux", ["running", "no-server"])
def test_given_live_t3_thread_when_listing_sessions_then_ls_shows_its_send_line(world, monkeypatch, tmux):
    assert launch("cx", "task", "--model", "test-model").exit_code == 0
    title = json.loads((world.bin / "threads.json").read_text())[0]["title"]
    monkeypatch.setattr("ai_cli.tmux_binary.discover_sockets", lambda: ["default"] if tmux == "running" else [])
    monkeypatch.setattr("ai_cli.tmux_binary.argv_for_socket", lambda *args: ["true"])
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "fzf" else real_which(name))
    result = CliRunner().invoke(_cli_group, ["ls"])
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert title in result.output and "[T3]" in result.output
    assert 't3 thread send thread-1 "text"' in result.output
