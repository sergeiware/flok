"""Codex restart requires its own verified supervisor and launch metadata."""

import json
import shlex
from types import SimpleNamespace

import pytest

from ai_cli import session_registry
from ai_cli import session_restart as restart
from ai_cli.session_launch import engine_command


@pytest.fixture
def world(tmp_path, monkeypatch):
    identity = restart.CodexRestartIdentity("cx-example", "%42", "thread", "gen", 123, 9.0)
    script = tmp_path / "sessions" / "cx-example.sh"
    script.parent.mkdir()
    script.write_text("ai internal codex-restart-pin --expected-version", encoding="utf-8")
    meta = {"engine": "cx", "session": "cx-example"}
    (tmp_path / "session-meta-cx-example.json").write_text(json.dumps(meta), encoding="utf-8")
    child = SimpleNamespace(pid=456, ppid=lambda: 789, cmdline=lambda: ["sh", "--ai-cli-child-body"])
    supervisor = SimpleNamespace(pid=789, ppid=lambda: 1)
    agent = SimpleNamespace(
        create_time=lambda: 9.0,
        status=lambda: "running",
        parents=lambda: [child, supervisor],
        cwd=lambda: str(tmp_path),
    )
    monkeypatch.setattr(restart.psutil, "Process", lambda _: agent)
    monkeypatch.setattr(restart.config, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.setattr(restart, "_run", lambda _: f"cx-example\t%42\t789\tgen\t/bin/sh {shlex.quote(str(script))}")
    monkeypatch.setattr(restart, "_script_source", lambda *_: "ai internal codex-restart-pin --expected-version")
    monkeypatch.setattr(
        engine_command,
        "_engine_script_from_meta",
        lambda *_args, **_kwargs: "ai internal codex-restart-pin --expected-version",
    )
    monkeypatch.setattr(restart, "_restart_pin_gate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(restart, "_identity", lambda pid: f"birth-{pid}")
    return identity, agent, child, meta, tmp_path


def test_managed_codex_is_bound_to_supervisor_and_child(world):
    identity, _, _, _, _ = world
    managed = restart.codex_managed_gate(identity, {"min_uptime_seconds": 0})
    assert (managed.supervisor_pid, managed.child_pid, managed.agent_identity) == (789, 456, "birth-123")


def test_old_supervisor_without_version_pin_is_refused(world, monkeypatch):
    identity, *_ = world
    monkeypatch.setattr(restart, "_compatible", lambda *_: True)
    monkeypatch.setattr(restart, "_script_source", lambda *_: "ai internal codex-restart-pin")
    with pytest.raises(restart.Refusal, match="supervisor-upgrade-required"):
        restart.codex_managed_gate(identity, {"min_uptime_seconds": 0})


@pytest.mark.parametrize("failure", ["birth", "pane", "parent", "child", "metadata", "source"])
def test_unproved_codex_ownership_is_refused(world, monkeypatch, failure):
    identity, agent, child, meta, root = world
    if failure == "birth":
        agent.create_time = lambda: 10.0
    elif failure == "pane":
        monkeypatch.setattr(restart, "_run", lambda _: "cx-example\t%99\t789\tgen\t/bin/sh unknown")
    elif failure == "parent":
        agent.parents = list
    elif failure == "child":
        child.cmdline = lambda: ["sh"]
    elif failure == "metadata":
        meta["engine"] = "c"
        (root / "session-meta-cx-example.json").write_text(json.dumps(meta), encoding="utf-8")
    else:
        monkeypatch.setattr(restart, "_script_source", lambda *_: "unknown program")
    with pytest.raises(restart.Refusal):
        restart.codex_managed_gate(identity, {"min_uptime_seconds": 0})


def _recorded_pair(monkeypatch, **changes):
    """An older script's own pane token, recorded beside the run generation at supervisor start."""
    recorded = {"pid": 789, "generation": "gen", "tmux": {"session_id": "$3", "generation": "old-token"}} | changes
    row = {"name": "cx-example", "kind": "local", "generation": "gen", "supervisor_identity": recorded}
    monkeypatch.setattr(session_registry, "load_registry", lambda: {"sessions": [row]})


def _older_pane(monkeypatch, root):
    script = shlex.quote(str(root / "sessions" / "cx-example.sh"))

    def run(argv):
        return "$3\n" if argv[-1] == "#{session_id}" else f"cx-example\t%42\t789\told-token\t/bin/sh {script}"

    monkeypatch.setattr(restart, "_run", run)


def test_an_older_scripts_recorded_pane_token_proves_the_run_generation(world, monkeypatch):
    identity, *_, root = world
    _older_pane(monkeypatch, root)
    _recorded_pair(monkeypatch)
    assert restart.codex_managed_gate(identity, {"min_uptime_seconds": 0}).generation == "gen"


@pytest.mark.parametrize(
    "changes",
    [
        {"pid": 790},
        {"generation": "earlier-run"},
        {"tmux": {"session_id": "$4", "generation": "old-token"}},
        {"tmux": {"session_id": "$3", "generation": "other-token"}},
        {"tmux": None},
    ],
)
def test_a_pane_token_without_its_exact_recorded_pair_is_refused(world, monkeypatch, changes):
    identity, *_, root = world
    _older_pane(monkeypatch, root)
    _recorded_pair(monkeypatch, **changes)
    with pytest.raises(restart.Refusal, match="identity"):
        restart.codex_managed_gate(identity, {"min_uptime_seconds": 0})
