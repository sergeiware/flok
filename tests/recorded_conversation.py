"""The conversation a stopped session leaves on disk, for tests whose launch resumes one."""

import json
import uuid
from pathlib import Path

from ai_cli.cc_migrate import cc_project_dir


def record_claude(repo_root: Path, title: str) -> None:
    worktree = repo_root / ".worktrees" / title
    project = cc_project_dir(worktree if worktree.is_dir() else repo_root)
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{uuid.uuid4()}.jsonl").write_text("{}\n", encoding="utf-8")


def record_codex(codex_home: Path, title: str) -> None:
    thread = str(uuid.uuid4())
    day = codex_home / "sessions" / "2026" / "01" / "02"
    day.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "payload": {"id": thread}}
    (day / f"rollout-2026-01-02T00-00-00-{thread}.jsonl").write_text(json.dumps(meta) + "\n", encoding="utf-8")
    with (codex_home / "session_index.jsonl").open("a", encoding="utf-8") as index:
        index.write(json.dumps({"id": thread, "thread_name": title}) + "\n")
