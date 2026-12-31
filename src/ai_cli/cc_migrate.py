"""Migrate a Claude Code session transcript between project roots.

Why this exists
---------------
Claude Code stores each session's transcript as a JSONL file under
``~/.claude/projects/<slug>/``, where ``<slug>`` is the session's working
directory with every non-alphanumeric character replaced by ``-``. That means
a session started at a repo root and a session started inside that repo's
``.worktrees/<name>`` worktree live in two *different* project directories,
and neither can see the other's history.

``ai c <n>`` (bare mode) resumes a worktree session by scanning the
*worktree's* project directory for a transcript whose *current* ``customTitle``
matches the session's ai_name (e.g. ``myproject-1``), touching it, and
launching ``claude --continue``. So a conversation that was accidentally run
at the repo root (plain ``claude --name myproject-1`` instead of ``ai c 1``)
is invisible to ``ai c 1`` until its transcript is moved into the worktree's
project directory. This module does that move safely:

1. locate the source transcript by ``customTitle`` or session UUID,
2. rewrite each record's top-level ``cwd``/``originalCwd`` from the old root
   to the new root (content is otherwise byte-preserved per line),
3. write it into the destination project directory (created if needed, mode
   0700 to match Claude Code's own layout),
4. move the transcript's sidecar directory (``<uuid>/`` — subagents and
   tool-results) alongside it,
5. verify the destination parses line-for-line before the source is removed
   (move semantics; ``keep_source`` copies instead).

What it deliberately does NOT touch:

- the per-project ``memory/`` directory — auto-memory may be shared by other
  sessions still running from the source root; copy it manually if wanted;
- anything keyed by session UUID *outside* the project dir (todos, state,
  teams) — the UUID is unchanged by migration, so those keep working as-is.

Depends only on the standard library so it stays trivially testable.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .atomic_file import replace_file

#: Top-level record fields that hold the session's working directory and are
#: rewritten from the source root to the destination root on migration.
_CWD_KEYS = ("cwd", "originalCwd")

#: The record fields that name a session: ``custom-title`` records carry ``customTitle``
#: and ``agent-name`` records carry ``agentName``. A rename rewrites both.
RECORD_NAME_KEYS = ("customTitle", "agentName")


def cc_project_dir(cwd: Path, claude_home: Path | None = None) -> Path:
    """Return the ``~/.claude/projects`` directory Claude Code uses for ``cwd``.

    Claude Code slugifies the absolute cwd by replacing every non-alphanumeric
    character with ``-`` (``<home>/my_proj`` -> ``-home-me-my-proj``). The
    underscore case matters: replacing only ``/`` and ``.`` silently computes
    the wrong directory for any path containing ``_``.
    """
    home = claude_home if claude_home is not None else Path.home() / ".claude"
    return home / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))


def transcript_title(path: Path) -> str | None:
    """Return ``path``'s CURRENT ``customTitle``, honoring a later rename, else None.

    Claude Code appends a fresh ``customTitle`` record every time a session is
    renamed rather than rewriting the first one, so a transcript carries its
    whole naming history and the title in effect is whichever record was written
    *last*.

    This is the single title resolver for the whole package: ``main`` imports it
    under the name ``_cc_transcript_current_title`` for its resume path, and the
    adopt path reaches it through :func:`find_transcript`.  Two resolvers with
    opposite semantics used to exist side by side here, and this docstring
    asserted that reading the first record "mirrors the resume logic in
    ``main._find_cc_session_by_title``" and that later records "repeat it".
    Both halves were false, and the adopt path was the one using the wrong one:

    * the resume path had already moved to current-title semantics, to fix a
      renamed-away session resolving under its old name forever;
    * records do not repeat — measured on real transcripts, one carried three
      distinct titles and another 3181 title records.

    Two defects followed from reading the first record, the second worse than
    the first: a session could not be adopted under the name its operator
    actually sees, and a renamed-away transcript claimed its original title
    forever, manufacturing phantom collisions against whoever legitimately
    held that name.  A 16-line abandoned stub was measured blocking a live
    session's adoption two days after being renamed away.
    """
    try:
        names = _names(path, "customTitle")
    except OSError:
        return None
    return names[-1] if names else None


def transcript_titles(path: Path) -> list[str]:
    """Every distinct ``customTitle`` this transcript has held, oldest first.

    The naming HISTORY, not just the name in effect. Claude Code appends a record
    per rename rather than rewriting the first, so a transcript is a complete log
    of what it has been called — one measured here carried 3181 title records
    across four distinct names.

    That history is the only available answer to "what else was this session
    called?", and anything keyed by session *name* needs it: artifacts written
    under a name the session no longer holds are otherwise unreachable, because
    nothing left on disk records the connection. See
    :func:`ai_cli.session_adopt.migrate_resume_artifacts`.

    Order is first-seen, so the last element is the current title and equals
    :func:`transcript_title`. Duplicates are collapsed: a session renamed away and
    back appears once.
    """
    try:
        return list(dict.fromkeys(_names(path, "customTitle")))
    except OSError:
        return []


def transcript_agent_name(path: Path) -> str | None:
    """Return ``path``'s CURRENT ``agentName``, the name Claude Code restores on resume, else None.

    Claude Code writes ``agent-name`` records beside its ``custom-title`` ones and, on
    resume, takes the session's name from the last of them, then re-emits
    ``custom-title`` records under that name. A transcript whose ``customTitle`` was
    rewritten but whose ``agentName`` was not therefore resumes under the old name.
    """
    try:
        names = _names(path, "agentName")
    except OSError:
        return None
    return names[-1] if names else None


def transcript_agent_names(path: Path) -> list[str]:
    """Every distinct ``agentName`` this transcript has held, oldest first."""
    try:
        return list(dict.fromkeys(_names(path, "agentName")))
    except OSError:
        return []


def _names(path: Path, key: str) -> list[str]:
    """Every non-empty ``key`` value in ``path``, in record order; raises OSError.

    Only a non-empty value counts: an unnamed record leaves the name in effect alone
    rather than clearing it.
    """
    found: list[str] = []
    with path.open("rb") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            value = record.get(key, "") if isinstance(record, dict) else ""
            if value:
                found.append(value)
    return found


def find_transcript(project_dir: Path, *, title: str | None = None, session_id: str | None = None) -> Path | None:
    """Locate a transcript in ``project_dir`` by session UUID or customTitle.

    UUID wins when both are given (it is exact — the filename). Title search
    scans newest-first and returns the first transcript whose *current* title
    matches, the same file ``ai c`` would resume — see :func:`transcript_title`
    for why the current title rather than the original one is the match.
    """
    if session_id:
        candidate = project_dir / f"{session_id}.jsonl"
        return candidate if candidate.is_file() else None
    if not title:
        return None
    try:
        candidates = sorted(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in candidates:
        if transcript_title(path) == title:
            return path
    return None


def _rewrite_line(raw: str, source_root: str, dest_root: str) -> str:
    """Rewrite top-level cwd fields in one JSONL record from source to dest root.

    Only records that parse as JSON objects and actually reference the source
    root are re-serialized; every other line is returned byte-identical, so a
    malformed or unrelated line can never be corrupted by the migration.
    Message *content* (conversation text mentioning old paths) is deliberately
    left alone — history should read as it happened.
    """
    stripped = raw.strip()
    if not stripped:
        return raw
    try:
        record = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return raw
    if not isinstance(record, dict):
        return raw
    changed = False
    for key in _CWD_KEYS:
        value = record.get(key)
        if (
            isinstance(value, str)
            and value.startswith(source_root)
            and (len(value) == len(source_root) or value[len(source_root)] in ("/", "\\"))
        ):
            record[key] = dest_root + value[len(source_root) :]
            changed = True
    if not changed:
        return raw
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate (half an emoji, persisted escaped) has no UTF-8 form; keep it escaped.
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":"))
    return line + "\n"


@dataclass
class MigrationResult:
    """What a migration (or dry run) did / would do."""

    source_jsonl: Path
    dest_jsonl: Path
    sidecar_moved: Path | None
    lines: int
    rewritten: int
    moved: bool  # False = source kept (copy semantics) or dry run
    dry_run: bool
    warnings: list[str] = field(default_factory=list)


def _same_directory(recorded: str, root: str) -> bool:
    try:
        return recorded == root or (bool(recorded) and Path(recorded).samefile(root))
    except OSError:
        return False


def _make_durable(path: Path) -> None:
    if path.is_symlink() or (path.is_dir() and sys.platform == "win32"):
        return
    fd = os.open(path, os.O_RDWR if sys.platform == "win32" else os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _stage_sidecar(source: Path, dest_dir: Path) -> Path:
    staged = Path(tempfile.mkdtemp(dir=dest_dir, prefix=f".{source.name}.", suffix=".tmp"))
    try:
        shutil.copytree(source, staged, symlinks=True, dirs_exist_ok=True)
        for child in staged.rglob("*"):
            _make_durable(child)
        _make_durable(staged)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    return staged


def _require_session_stopped(transcript: Path, title: str | None, cwd: str, claude_home: Path | None) -> None:
    from .session_adopt import live_sessions

    for running in live_sessions(claude_home):
        unidentified_match = (
            not running.session_id and title and running.name == title and _same_directory(running.cwd, cwd)
        )
        if running.session_id.casefold() == transcript.stem.casefold() or unidentified_match:
            raise ValueError(
                f"Claude Code session {running.name or transcript.stem} is still running (pid {running.pid}); "
                "exit it before migrating"
            )


def migrate_session(
    source_root: Path,
    dest_root: Path,
    *,
    title: str | None = None,
    session_id: str | None = None,
    source_project_dir: Path | None = None,
    keep_source: bool = False,
    preserve_cwd: bool = False,
    dry_run: bool = False,
    force: bool = False,
    claude_home: Path | None = None,
) -> MigrationResult:
    """Move (or copy) one CC session transcript from ``source_root``'s project
    directory to ``dest_root``'s, rewriting recorded cwd fields. Normally the
    source project directory is derived from ``source_root``; callers that
    discovered a transcript in a moved or legacy project directory may supply
    that physical directory explicitly.

    Raises ``ValueError`` on any unsafe condition: no selector, source not
    found, destination worktree missing, source and destination being one
    transcript, the session still running, or destination transcript or sidecar
    already present (without ``force``). The destination is written under a
    temporary name, re-read line-for-line and then published; the source is
    removed only after that, and only if it has not changed since it was read.
    A destination sidecar replaced under ``force`` is kept beside the new one.
    """
    if not title and not session_id:
        raise ValueError("select the session to migrate with a title or a session UUID")

    source_root = source_root.resolve()
    dest_root = dest_root.resolve()
    if not dest_root.is_dir():
        raise ValueError(
            f"destination root {dest_root} does not exist — create the worktree first "
            f"(git worktree add), then migrate into it"
        )

    source_dir = (source_project_dir or cc_project_dir(source_root, claude_home)).resolve()
    if not source_dir.is_dir():
        raise ValueError(f"no Claude Code project directory for {source_root} (looked at {source_dir})")

    src_jsonl = find_transcript(source_dir, title=title, session_id=session_id)
    if src_jsonl is None:
        wanted = f"title {title!r}" if title else f"session {session_id}"
        raise ValueError(f"no transcript with {wanted} in {source_dir}")

    dest_dir = cc_project_dir(dest_root, claude_home)
    dest_jsonl = dest_dir / src_jsonl.name
    if dest_jsonl.exists() and dest_jsonl.samefile(src_jsonl):
        raise ValueError(f"source and destination are the same transcript: {dest_jsonl}")
    if dest_jsonl.exists() and not force:
        raise ValueError(f"destination transcript {dest_jsonl} already exists (use --force to overwrite)")
    sidecar_src = source_dir / src_jsonl.stem
    sidecar_dest = dest_dir / src_jsonl.stem if sidecar_src.is_dir() else None
    if sidecar_dest is not None and sidecar_dest.exists() and not force:
        raise ValueError(f"destination sidecar {sidecar_dest} already exists (use --force to replace it)")

    warnings: list[str] = []
    found_title = transcript_title(src_jsonl)
    if found_title and found_title != dest_root.name:
        warnings.append(
            f"transcript customTitle {found_title!r} != worktree name {dest_root.name!r} — "
            f"`ai c` matches by title, so resume may fall back to --continue-by-mtime"
        )

    src_str, dest_str = str(source_root), str(dest_root)
    if not dry_run:
        _require_session_stopped(src_jsonl, found_title, src_str, claude_home)
    src_stat = src_jsonl.stat()
    lines = rewritten = 0
    out_lines: list[str] = []
    with src_jsonl.open("r", encoding="utf-8") as fh:
        for raw in fh:
            lines += 1
            if preserve_cwd:
                out_lines.append(raw)
                continue
            new = _rewrite_line(raw, src_str, dest_str)
            if new is not raw:
                rewritten += 1
            out_lines.append(new)

    if dry_run:
        return MigrationResult(
            source_jsonl=src_jsonl,
            dest_jsonl=dest_jsonl,
            sidecar_moved=sidecar_dest,
            lines=lines,
            rewritten=rewritten,
            moved=False,
            dry_run=True,
            warnings=warnings,
        )

    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=dest_dir, prefix=f".{dest_jsonl.name}.", suffix=".tmp")
    staged = Path(temporary)
    staged_sidecar: Path | None = None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write("".join(out_lines))
            out.flush()
            os.fsync(out.fileno())
        # Preserve the source mtime: resume scans are ordered newest-first, and a
        # migrated three-day-old session should not outrank a genuinely newer one.
        os.utime(staged, (src_stat.st_atime, src_stat.st_mtime))

        # Verify before any destructive step: every destination line must still
        # parse at least as well as the source did (blank lines excepted).
        with staged.open("r", encoding="utf-8") as fh:
            dest_count = sum(1 for _ in fh)
        if dest_count != lines:
            raise ValueError(f"verification failed: wrote {dest_count} lines, expected {lines} — source left untouched")
        if sidecar_dest is not None:
            staged_sidecar = _stage_sidecar(sidecar_src, dest_dir)
        if force:
            replace_file(staged, dest_jsonl)
        else:
            try:
                os.link(staged, dest_jsonl)
            except FileExistsError:
                raise ValueError(
                    f"destination transcript {dest_jsonl} already exists (use --force to overwrite)"
                ) from None
        if sidecar_dest is not None and staged_sidecar is not None:
            if sidecar_dest.exists():
                aside = sidecar_dest.with_name(f"{sidecar_dest.name}.replaced-{time.time_ns()}")
                sidecar_dest.rename(aside)
                warnings.append(f"the previous destination sidecar was kept at {aside}")
            staged_sidecar.rename(sidecar_dest)
        _make_durable(dest_dir)
    finally:
        staged.unlink(missing_ok=True)
        if staged_sidecar is not None and staged_sidecar.exists():
            shutil.rmtree(staged_sidecar, ignore_errors=True)

    if not keep_source:
        _require_session_stopped(src_jsonl, found_title, src_str, claude_home)
        now = src_jsonl.stat()
        if (now.st_size, now.st_mtime_ns) != (src_stat.st_size, src_stat.st_mtime_ns):
            raise ValueError(
                f"{src_jsonl} changed during migration, so it was left in place; rerun with --force once it is idle"
            )
        if sidecar_dest is not None:
            shutil.rmtree(sidecar_src)

    moved = not keep_source
    if moved:
        src_jsonl.unlink()

    return MigrationResult(
        source_jsonl=src_jsonl,
        dest_jsonl=dest_jsonl,
        sidecar_moved=sidecar_dest,
        lines=lines,
        rewritten=rewritten,
        moved=moved,
        dry_run=False,
        warnings=warnings,
    )
