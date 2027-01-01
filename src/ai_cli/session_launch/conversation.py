"""Where a stopped session's conversation is, and bringing it back before ``-r`` resumes it."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import NamedTuple

from .. import codex_rollouts, codex_session, transcript_restore
from .. import config as _config
from .. import session as _session
from ..cc_migrate import cc_project_dir
from ..launch_reporter import LaunchReporter
from ..session_clients import Antigravity
from . import claude_resume as _claude_resume


class Conversation(NamedTuple):
    id: str
    """Empty when nothing on this machine records which conversation the session had."""
    here: bool


def _slot_record(engine: str, title: str, suffix: str) -> dict:
    for prefix in (f"{engine}-", f"{engine}-r-"):
        path = _config.get_xdg_state_home() / "sessions" / f"{prefix}{title}{suffix}"
        with contextlib.suppress(OSError, ValueError):
            if isinstance(record := json.loads(path.read_text(encoding="utf-8")), dict):
                return record
    return {}


def _claude(title: str, repo_root: Path) -> Conversation:
    worktree = repo_root / _session.WORKTREE_DIR / title
    root = worktree if worktree.is_dir() else repo_root
    project = cc_project_dir(root)
    if _claude_resume._find_cc_session_candidates_by_title(root, title) or any(project.glob("*.jsonl*")):
        return Conversation("", True)
    newest = ""
    with contextlib.suppress(OSError):
        with (Path.home() / ".claude" / "history.jsonl").open(encoding="utf-8", errors="replace") as history:
            for line in history:
                with contextlib.suppress(ValueError, AttributeError):
                    entry = json.loads(line)
                    if entry.get("project") == str(root):
                        newest = str(entry.get("sessionId") or "") or newest
    return Conversation(newest, False)


def _codex(title: str) -> Conversation:
    record = _slot_record("cx", title, ".codex.json")
    saved = record.get("resumable") or {}
    thread = record.get("thread_id") or saved.get("thread_id") or codex_session.find_thread(title, resumable=False)
    if not thread:
        return Conversation("", False)
    return Conversation(thread, bool(codex_rollouts.paths(codex_session.codex_home() / "sessions", thread)))


def _antigravity(title: str) -> Conversation | None:
    """None without a recorded ID: the Antigravity launcher then finds or refuses the conversation itself."""
    conversation = str(_slot_record("g", title, ".agy.json").get("conversation_id") or "")
    if not conversation:
        return None
    return Conversation(conversation, Antigravity()._conversation_data(conversation) is not None)


def lookup(engine: str, title: str, repo_root: Path | None) -> Conversation | None:
    """The conversation of session ``title``, or None for a client this cannot be told for."""
    if engine == "cx":
        return _codex(title)
    if engine == "g":
        return _antigravity(title)
    if engine == "c" and repo_root is not None:
        return _claude(title, repo_root)
    return None


def ensure_local(engine: str, title: str, repo_root: Path | None, *, dry_run: bool, reporter: LaunchReporter) -> None:
    """Restore the conversation of ``title`` when this machine holds it in no form.

    Raises :class:`transcript_restore.TranscriptRestoreError` when it cannot be had.
    """
    found = lookup(engine, title, repo_root)
    if found is None or found.here:
        return
    nothing = "Nothing was started."
    if not found.id:
        raise transcript_restore.TranscriptRestoreError(
            f"no conversation of {title} is on this machine, and none is recorded that could be restored. {nothing}"
        )
    missing = f"conversation {found.id} of {title} is not on this machine"
    if not transcript_restore.configured():
        raise transcript_restore.TranscriptRestoreError(
            f"{missing} and no [resume_restore] command is configured to bring it back. {nothing}"
        )
    if dry_run:
        reporter.phase("resume").outcome(f"dry run: {missing}; a launch would restore it first")
        return
    reporter.phase("resume").outcome(f"{missing}; restoring it with the [resume_restore] command")
    transcript_restore.restore_session(found.id)
    again = lookup(engine, title, repo_root)
    if again is None or not again.here:
        raise transcript_restore.TranscriptRestoreError(
            f"{missing}, and the restore command did not bring it back. {nothing}"
        )
