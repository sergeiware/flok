"""What this host's session registries record about a session."""

from __future__ import annotations

import os
from pathlib import Path

from .. import config as _config
from .. import session_registry as _session_registry
from ..canonical_worktrees import (
    CanonicalWorktreeRegistryError,
    _load_registry,
    get_canonical_worktree_registry_path,
)
from ..launch_reporter import LaunchReporter


def enter_recorded_repo(name: str, reporter: LaunchReporter) -> None:
    """Stand in the repository this host records for the session being resumed by its full name.

    ``-r NAME`` otherwise reads the task prefix from the current directory, so a resume
    started from a timer or another folder refused although the session is recorded.
    No record, or records in two repositories, leaves the current directory in place.
    """
    try:
        entries = _load_registry(get_canonical_worktree_registry_path())["worktrees"]
    except (OSError, CanonicalWorktreeRegistryError) as exc:
        reporter.detail("resume", f"canonical registry unreadable, staying in {Path.cwd()}: {exc}")
        return
    roots = set()
    for entry in entries:
        path = Path(entry["path"])
        if str(entry.get("session_name", "")).casefold() == name.casefold() and path.is_dir():
            owner = _config._linked_worktree_owner(path) if (path / ".git").is_file() else None
            roots.add((owner or _config._project_root(path)).resolve())
    if len(roots) == 1:
        root = roots.pop()
        if root != Path.cwd().resolve():
            os.chdir(root)
            reporter.phase("resume").outcome(f"{name} is recorded in {root}; launching from there")


def holds_canonical_record(session_name: str) -> bool:
    """Whether this machine's session registry holds a non-probe record for ``session_name``."""
    try:
        sessions = _session_registry.load_registry()["sessions"]
    except Exception:
        return False
    return any(
        record.get("kind") == "local" and record.get("name") == session_name and not record.get("probe")
        for record in sessions
    )
