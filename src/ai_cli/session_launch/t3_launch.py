"""Choose the T3 frontend, reuse its launch identity and start an admitted thread."""

import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .. import config, launch_lock, session, session_launch_state, session_naming, t3
from ..launch_reporter import LaunchReporter
from .identity import _NamingRequest


def selected(
    configured: dict, engine: str, terminal: bool, attach: bool, terminal_only: bool, reporter: LaunchReporter
) -> bool:
    try:
        frontend = "terminal" if terminal else config.read_launch_frontend(configured, engine)
    except ValueError as exc:
        reporter.error("request", str(exc))
        sys.exit(1)
    return frontend == "t3" and attach and not terminal_only


def prepare_identity(
    engine: str,
    name: str,
    prefix: str,
    naming: _NamingRequest,
    dry_run: bool,
    reporter: LaunchReporter,
    reattach: Callable,
) -> tuple[str, _NamingRequest] | None:
    requested = (
        session_naming.compose_session_name(name, naming.custom) if naming.custom else session._slot_name(name, prefix)
    )
    terminal_slot = session._resolve_explicit_tmux_slot(engine, prefix, requested) if requested else None
    if terminal_slot is not None:
        if dry_run:
            reporter.phase("session").outcome(f"dry run: reattach terminal session {terminal_slot[1]}; nothing started")
        else:
            reattach(tmux_socket=None, ai_name=terminal_slot[1], session_id=terminal_slot[0])
        return None
    try:
        rows = t3.threads(config._project_root(Path.cwd()))
        candidate = session_naming.compose_session_name(prefix, requested)
        existing = next((row for row in rows if row["title"] in (name, candidate)), None)
        if existing is not None:
            return existing["title"], replace(naming, custom=None)
    except t3.T3Error as exc:
        reporter.error("session", str(exc))
        sys.exit(1)
    return name, naming


def finish(
    engine: str, session_id: str, title: str, extra_args: list[str], worktree: bool, reporter: LaunchReporter
) -> None:
    try:
        existing = next(
            (row for row in t3.threads(config._project_root(Path.cwd()), add_if_missing=True) if row["title"] == title),
            None,
        )
        if existing is None:
            message, flags = t3.launch_arguments(engine, title, list(extra_args))
            existing = t3.start(config._project_root(Path.cwd()), title, message, flags, worktree=worktree)
        t3.record_launch(session_id, config._project_root(Path.cwd()), existing)
        t3.remember(config._project_root(Path.cwd()))
        reporter.phase("session").outcome(t3.describe(existing))
    except t3.T3Error as exc:
        reporter.error("session", str(exc))
        sys.exit(1)
    finally:
        session_launch_state.settle_admission(session_id)
        launch_lock.release()
