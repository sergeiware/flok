"""A probe session ends once it is detached and nobody is left to use it.

Each test runs ``ai session-reaper probes`` against a private tmux server and real
processes; only the worktree retirement is observed rather than performed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import uuid

import pytest
from conftest import run_cli
from process_ownership import spawn_owned_python

from ai_cli import config, probe_reaper, tmux_binary
from ai_cli.session_retire import RetireError

pytestmark = [
    pytest.mark.real_tmux,
    pytest.mark.skipif(sys.platform == "win32" or shutil.which("tmux") is None, reason="needs tmux"),
]


@pytest.fixture
def host(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="pr-") as sockets:
        command = ["tmux", "-S", f"{sockets}/s"]
        monkeypatch.setattr(tmux_binary, "command", lambda override=None: command)
        monkeypatch.delenv("AI_TMUX_SESSION", raising=False)
        state = config.get_xdg_state_home()
        (state / "sessions").mkdir(parents=True, exist_ok=True)
        yield command, state
        subprocess.run([*command, "kill-server"], capture_output=True, check=False)


def _start(host, **meta) -> str:
    command, state = host
    session = f"cx-probe-{uuid.uuid4().hex[:8]}"
    subprocess.run([*command, "new-session", "-d", "-s", session, "sleep 60"], check=True)
    document = {"engine": "cx", "ai_name": session, **meta}
    (state / f"session-meta-{session}.json").write_text(json.dumps(document), encoding="utf-8")
    return session


def _running(host) -> set[str]:
    listed = subprocess.run(
        [*host[0], "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, check=False
    )
    return set(listed.stdout.split())


def _codex(host, session: str, **record) -> None:
    (host[1] / "sessions" / f"{session}.codex.json").write_text(json.dumps(record), encoding="utf-8")


def _gone_launcher() -> dict:
    finished = spawn_owned_python("")
    finished.wait()
    return {"pid": finished.pid, "started": 1.0}


def test_only_a_probe_whose_launcher_is_gone_is_ended(host, tmp_path):
    orphan = _start(host, probe=True, launcher=_gone_launcher())
    mine = _start(host, probe=True, launcher=probe_reaper.launcher_identity())
    ordinary = _start(host, launcher=_gone_launcher())

    run_cli(["ai", "session-reaper", "probes"])

    assert orphan not in _running(host)
    assert {mine, ordinary} <= _running(host)


def test_a_dry_run_ends_nothing_and_names_what_it_would_end(host):
    orphan = _start(host, probe=True, launcher=_gone_launcher())

    _code, out, err = run_cli(["ai", "session-reaper", "probes", "--dry-run"])

    assert orphan in _running(host)
    assert f"would end {orphan}: its launcher is gone" in out + err


@pytest.mark.parametrize(
    ("events", "ended"),
    [(None, True), (["task_started", "task_complete"], True), (["task_complete", "task_started"], False)],
)
def test_a_probe_with_no_recorded_launcher_is_ended_only_without_a_turn_in_progress(host, tmp_path, events, ended):
    session = _start(host, probe=True)
    if events is None:
        _codex(host, session, thread_id=None)
    else:
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(
            "".join(json.dumps({"type": "event_msg", "payload": {"type": kind}}) + "\n" for kind in events),
            encoding="utf-8",
        )
        _codex(host, session, thread_id="t", rollout_path=str(rollout))

    run_cli(["ai", "session-reaper", "probes"])

    assert (session not in _running(host)) is ended


def test_an_ended_probe_has_its_worktree_retired_and_a_refusal_keeps_it(host, tmp_path):
    session = _start(host, probe=True, probe_repo=str(tmp_path), launcher=_gone_launcher())
    asked = []

    def refuse(repo, title):
        asked.append((repo, title))
        raise RetireError("uncommitted work")

    assert probe_reaper.end_abandoned(host[1], refuse) == [(session, "ended; worktree kept: uncommitted work")]
    assert asked == [(tmp_path, session)]


def test_regenerating_a_running_probes_script_keeps_its_launcher(host):
    recorded = {"pid": 4242, "started": 5.0}
    session = _start(host, probe=True, launcher=recorded)
    legacy = _start(host, probe=True)

    assert probe_reaper.launcher_record(host[1], session) == {"launcher": recorded}
    assert probe_reaper.launcher_record(host[1], legacy) == {}
    assert probe_reaper.launcher_record(host[1], "cx-probe-new") == {"launcher": probe_reaper.launcher_identity()}


def test_a_new_probe_whose_launcher_cannot_be_told_is_kept_while_it_starts(host):
    session = _start(host, probe=True, launcher=None)
    _codex(host, session, thread_id=None)

    run_cli(["ai", "session-reaper", "probes"])

    assert session in _running(host)
