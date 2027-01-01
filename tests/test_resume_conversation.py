"""``-r`` finds a compressed conversation, restores a missing one, and starts nothing when it cannot."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from conftest import run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from test_session_reuse_gate import stopped_session  # noqa: F401

from ai_cli import codex_rollouts, codex_session, config, launch_reporter, transcript_restore
from ai_cli.canonical_worktrees import register_canonical_worktree
from ai_cli.cc_migrate import cc_project_dir
from ai_cli.session_clients import PRESENT, Codex
from ai_cli.session_launch import conversation

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

THREAD = "01999999-aaaa-7bbb-8ccc-000000000001"


@pytest.fixture
def codex_home(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "session_index.jsonl").write_text(json.dumps({"id": THREAD, "thread_name": "alpha"}) + "\n")
    return home


def _rollout(home: Path, cwd: Path) -> Path:
    path = home / "sessions" / "2026" / "01" / "02" / f"rollout-2026-01-02T00-00-00-{THREAD}.jsonl.zst"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "session_meta", "payload": {"id": THREAD, "cwd": str(cwd)}},
        {"type": "turn_context", "payload": {"model": "model-one", "effort": "high"}},
    ]
    path.write_bytes(codex_rollouts.pack(path, "".join(json.dumps(line) + "\n" for line in lines).encode()))
    return path


def _restore_with(monkeypatch, script: Path, body: str) -> None:
    script.write_text(body, encoding="utf-8")
    path = config.get_xdg_config_home() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    command = json.dumps([sys.executable, str(script), "{session_id}"])
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    table = f"[resume_restore]\ncommand = {command}\n"
    declared = "[resume_restore]\n" in existing
    updated = existing.replace("[resume_restore]\n", table, 1) if declared else f"{existing}\n{table}"
    path.write_text(updated, encoding="utf-8")


def _ensure(engine: str, title: str, repo: Path | None = None) -> None:
    conversation.ensure_local(engine, title, repo, dry_run=False, reporter=launch_reporter.active())


def test_given_only_a_compressed_rollout_when_looked_up_then_it_is_found_and_resumable(codex_home, tmp_path):
    path = _rollout(codex_home, tmp_path)

    assert codex_session.find_thread("alpha") == THREAD
    assert Codex(home=codex_home.parent).probe_thread(tmp_path, THREAD).state == PRESENT
    assert codex_session.resume_model_flags(THREAD, []) == ["-m", "model-one", "-c", 'model_reasoning_effort="high"']
    assert conversation.lookup("cx", "alpha", None) == (THREAD, True)
    assert path.is_file()


def test_given_no_rollout_when_the_restore_command_writes_one_then_the_resume_goes_on(
    codex_home, tmp_path, monkeypatch
):
    target = codex_home / "sessions" / f"rollout-x-{THREAD}.jsonl"
    _restore_with(
        monkeypatch,
        tmp_path / "restore.py",
        f"import pathlib\np = pathlib.Path({str(target)!r})\np.parent.mkdir(exist_ok=True)\np.write_text('x')\n",
    )

    _ensure("cx", "alpha")

    assert target.is_file()


@pytest.mark.parametrize("body", ["raise SystemExit(1)", "pass"], ids=["fails", "restores-nothing"])
def test_given_a_restore_that_brings_nothing_back_when_resuming_then_it_stops(codex_home, tmp_path, monkeypatch, body):
    _restore_with(monkeypatch, tmp_path / "restore.py", body)

    with pytest.raises(transcript_restore.TranscriptRestoreError):
        _ensure("cx", "alpha")


def test_given_a_missing_antigravity_conversation_when_resuming_then_it_is_restored_by_its_id(tmp_path, monkeypatch):
    cid = str(uuid.uuid4())
    record = config.get_xdg_state_home() / "sessions" / "g-alpha.agy.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"conversation_id": cid}))
    store = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
    _restore_with(
        monkeypatch,
        tmp_path / "restore.py",
        "import pathlib, sys\n"
        f"d = pathlib.Path({str(store)!r})\nd.mkdir(parents=True, exist_ok=True)\n"
        "(d / (sys.argv[1] + '.db')).write_text('x')\n",
    )

    _ensure("g", "alpha")

    assert (store / f"{cid}.db").is_file()


def test_given_a_missing_claude_transcript_when_resuming_then_the_id_in_the_history_is_restored(tmp_path, monkeypatch):
    repo = tmp_path / "myproject"
    worktree = repo / ".worktrees" / "alpha"
    worktree.mkdir(parents=True)
    sid = str(uuid.uuid4())
    history = Path.home() / ".claude" / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text(json.dumps({"project": str(worktree), "sessionId": sid}) + "\n")
    project = cc_project_dir(worktree)
    _restore_with(
        monkeypatch,
        tmp_path / "restore.py",
        "import pathlib, sys\n"
        f"d = pathlib.Path({str(project)!r})\nd.mkdir(parents=True, exist_ok=True)\n"
        "(d / (sys.argv[1] + '.jsonl')).write_text('{}')\n",
    )

    _ensure("c", "alpha", repo)

    assert (project / f"{sid}.jsonl").is_file()


def test_given_a_missing_conversation_and_a_failing_restore_when_the_command_resumes_then_nothing_starts(
    stopped_session,  # noqa: F811
    codex_home,
    tmp_path,
    monkeypatch,
):
    _restore_with(monkeypatch, tmp_path / "restore.py", "raise SystemExit(1)")
    clients = tmp_path / "bin"
    clients.mkdir()
    for name in ("codex", "codex.cmd"):
        (clients / name).write_text("", encoding="utf-8")
        (clients / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{clients}{os.pathsep}{os.environ['PATH']}")
    title = "myp-box-7"
    checkout = stopped_session / ".worktrees" / title
    subprocess.run(["git", "-C", str(stopped_session), "worktree", "add", "-q", str(checkout)], check=True)
    register_canonical_worktree(checkout, engine="codex", session_name=title)
    (codex_home / "session_index.jsonl").write_text(json.dumps({"id": THREAD, "thread_name": title}) + "\n")
    slots = config.get_xdg_state_home() / "sessions"
    before = sorted(slots.glob("*")) if slots.is_dir() else []

    monkeypatch.chdir(stopped_session)
    code, out, err = run_cli(["ai", "cx", title, "-r", "-b"], config.load_config())

    assert code == 1, out + err
    assert f"conversation {THREAD} of {title} is not on this machine" in out + err
    assert "Transcript restore" in out + err
    assert (sorted(slots.glob("*")) if slots.is_dir() else []) == before


def test_given_a_session_stopped_before_its_first_prompt_when_restarted_then_it_starts_fresh(tmp_path):
    code, out, err = run_cli(["ai", "internal", "resolve-continue-target", str(tmp_path), "alpha", "--restart"])

    assert (code, out) == (0, ""), err
