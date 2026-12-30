"""Finding a session by its name: which host holds it, whether it is active, how to reach it.

A name is unique on every machine that shares the registry, so its registry row says
where the session lives. ``ai locate-session`` reads four things:

1. the row: title, host, client, repo, kind and worktree;
2. on the host that holds it, the tmux session, the worktree and the client transcript;
3. on another host, the heartbeat reading of ``fleet-liveness status``: its word and rung;
4. the messaging rung ``message-transports resolve`` picks for ``title@host``.

The last two are separate tools an environment may install. They are run only when
they are on ``PATH`` and never imported, and their absence is said, not guessed around.
A tool that runs past its bound reads as a timeout, never as an answer.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import config, session_clients, session_naming, session_registry, t3
from . import name_registry as reg

ENGINES = ("c", "g", "p", "cx")
LIVENESS_TOOL = "fleet-liveness"
TRANSPORTS_TOOL = "message-transports"
TOOL_TIMEOUT_S = 20


@dataclass
class Located:
    row: dict | None
    local: dict | None
    liveness: dict | None
    reach: dict | None
    notes: list[str]
    stale_tip: str | None = None
    t3: list[dict] = field(default_factory=list)

    def as_json(self) -> dict:
        result: dict[str, object] = {
            "row": self.row,
            "local": self.local,
            "liveness": self.liveness,
            "reach": self.reach,
            "freshness": "stale" if self.stale_tip else "fresh",
            "liveness_reading": None,
        }
        if self.liveness is not None and self.row is not None:
            target = f"{self.row.get('title') or self.row.get('token')}@{self.row.get('machine')}"
            result["liveness_reading"] = liveness_reading(self.liveness, target)
        if self.t3 or self.notes:
            result.update(t3=self.t3, notes=self.notes)
        return result


def _run_tool(tool: str, *args: str) -> dict | None:
    """``tool``'s JSON answer, or None when it is not on PATH or did not answer."""
    path = shutil.which(tool)
    if path is None:
        return None
    try:
        result = subprocess.run([path, *args], capture_output=True, text=True, timeout=TOOL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return {"error": f"{tool} timed out after {TOOL_TIMEOUT_S} s", "timed_out": True}
    except OSError as exc:
        return {"error": f"{tool} did not answer: {exc}"}
    try:
        value = json.loads(result.stdout)
    except ValueError:
        return {"error": f"{tool} exited {result.returncode} without JSON: {(result.stderr or result.stdout).strip()}"}
    return value if isinstance(value, dict) else {"answer": value}


def _row_for(snapshot: reg.Snapshot, query: str) -> dict | None:
    if query in snapshot.rows:
        return snapshot.rows[query]
    return next((row for row in snapshot.rows.values() if row.get("title") == query), None)


def _tmux_sessions() -> list[str]:
    from .session import _tmux_session_names

    return _tmux_session_names()


def local_reading(row: dict, projects_root: Path) -> dict:
    """The tmux session, the worktree and the transcript of a row this host holds."""
    title = str(row.get("title") or "")
    live = set(_tmux_sessions())
    tmux = next(
        (name for engine in ENGINES for name in (f"{engine}-{title}", f"{engine}-r-{title}") if name in live), None
    )
    worktree = reg.worktree_path(row, projects_root)
    client = session_clients.ADAPTERS.get(str(row.get("client")))
    transcript = None
    if client is not None:
        probe = client().probe_transcript(worktree.resolve(strict=False) if worktree else None, title)
        transcript = {"state": probe.state, "reason": probe.reason}
    exists = bool(worktree and worktree.exists())
    state = (
        "active" if tmux else ("inactive" if exists or (transcript and transcript["state"] == "present") else "gone")
    )
    return {
        "state": state,
        "tmux": tmux,
        "worktree": str(worktree) if worktree else None,
        "worktree_exists": exists,
        "transcript": transcript,
    }


def locate(registry: reg.Registry, query: str, host: str, *, projects_root: Path) -> Located:
    """All four readings for a name or a full title; ``row`` is None when nothing holds it."""
    notes: list[str] = []
    stale_tip = None
    try:
        snapshot = registry.snapshot()
    except reg.RegistryUnreachableError as exc:
        snapshot = registry.snapshot(fetch=False)
        stale_tip = f"the registry is unreachable ({exc}); showing the last fetched tip"
        notes.append(stale_tip)
    row = _row_for(snapshot, query)
    cfg = config.load_config(read_only=True)
    records = session_registry.load_registry()["sessions"]
    if row is not None and session_naming.machine_identity(host).matches(str(row.get("machine"))):
        records = [*records, {**row, "cwd": str(projects_root / row["repo"])}]
    threads, _, t3_notes = t3.lookup(cfg, records)
    notes.extend(t3_notes)
    matches = [
        thread
        for thread in threads
        if (row is None or thread.get("launch_name"))
        and (
            query.casefold()
            in {
                str(thread.get("name", "")).casefold(),
                str(thread.get("title", "")).casefold(),
                str(thread.get("launch_name", "")).casefold(),
            }
            or (row is not None and thread.get("name") == row["title"])
        )
    ]
    matches = list({(thread.get("project"), thread.get("threadId")): thread for thread in matches}.values())
    if matches:
        thread = matches[0]
        local = {
            "state": thread["run_state"],
            "tmux": None,
            "worktree": thread["worktree"],
            "worktree_exists": None,
            "transcript": None,
            "frontend": "t3",
            "threadId": thread.get("threadId"),
        }
        reach = {"rung": "t3", "send": thread["send"]}
        return Located(row, local, None, reach, notes, stale_tip, matches)
    if row is None:
        held = {str(held_row.get("title")) for held_row in snapshot.rows.values() if held_row.get("title")}
        found = next((s for s in unregistered_sessions(projects_root, held) if s["title"] == query), None)
        if found is None:
            return Located(None, None, None, None, notes, stale_tip)
        local = {
            "state": "active" if found["tmux"] else "inactive",
            "tmux": found["tmux"],
            "worktree": found["worktree"],
            "worktree_exists": found["worktree"] is not None,
            "transcript": None,
            "unregistered": True,
            "title": found["title"],
            "resume": found["resume"],
        }
        notes.append("named before the session-name registry: no row holds it, so it has no first name")
        return Located(None, local, None, None, notes, stale_tip)
    title, machine = str(row.get("title") or row.get("token")), str(row.get("machine"))
    local = liveness = None
    if session_naming.machine_identity(host).matches(machine):
        local = local_reading(row, projects_root)
    else:
        liveness = _run_tool(LIVENESS_TOOL, "status", "--session", f"{title}@{machine}", "--json")
        if liveness is None:
            notes.append(f"{LIVENESS_TOOL} is not installed, so whether the session is active on {machine} is unknown")
    reach = _run_tool(TRANSPORTS_TOOL, "resolve", "--target", f"{title}@{machine}", "--json")
    if reach is None:
        notes.append(f"{TRANSPORTS_TOOL} is not installed, so no messaging rung was resolved")
    return Located(row, local, liveness, reach, notes, stale_tip)


def liveness_reading(liveness: dict, target: str) -> str:
    """The located session's record as ``<word> (via <rung>)``, or ``unknown: <why>``.

    ``fleet-liveness status --json`` answers ``{"identities": [record, ...]}``; a record's
    ``status`` is its word as the tool prints it (``live``, ``stale(<age>)``, ``gone``,
    ``undetermined``), and ``rung`` is the channel that carried the heartbeat.
    """
    if "error" in liveness:
        return f"unknown: {liveness['error'] if liveness.get('timed_out') else f'{LIVENESS_TOOL} did not answer'}"
    records = liveness.get("identities")
    if isinstance(records, list):
        if not records:
            return f"unknown: {LIVENESS_TOOL} has no heartbeat record for {target}"
        dicts = [record for record in records if isinstance(record, dict)]
        renamed = liveness.get("renamed")
        names = {target, renamed.get("to") if isinstance(renamed, dict) else None} - {None}
        record = next((r for r in dicts if r.get("identity") in names), None)
        if record is None:
            return f"unknown: {LIVENESS_TOOL} has no heartbeat record for {target}"
        word = record.get("status") or record.get("liveness")
        if isinstance(word, str) and word:
            rung = record.get("rung")
            return f"{word} (via {rung})" if isinstance(rung, str) and rung else word
    return f"unknown: unreadable {LIVENESS_TOOL} record"


def describe(located: Located) -> list[str]:
    if located.t3:
        lines = []
        for thread in located.t3:
            lines.extend(
                [
                    f"{thread['name']} [T3]",
                    f"state      {thread['run_state']}",
                    f"worktree   {thread['worktree'] or 'unknown'}",
                    f"thread     {thread.get('threadId') or 'unknown'}",
                    f"send with  {thread['send']}",
                ]
            )
        return lines + [f"note       {note}" for note in located.notes]
    lines = _describe_terminal(located)
    if located.row is None and located.local is None:
        lines.extend(f"note       {note}" for note in located.notes)
    return lines


def _describe_terminal(located: Located) -> list[str]:
    row = located.row
    if row is None:
        local = located.local
        if local is None:
            return []
        lines = [f"{local['title']}: unregistered session on this host"]
        lines.append(f"state      {local['state']}" + (f" (tmux {local['tmux']})" if local["tmux"] else ""))
        lines.append(f"worktree   {local['worktree'] or 'none'}")
        lines.append(f"resume     {local['resume']}")
        return lines + [f"note       {note}" for note in located.notes]
    title, machine = row.get("title") or row.get("token"), row.get("machine")
    lines = [f"{row['token']}: {title} on {machine} ({row.get('client') or 'no client'}, {row['kind']})"]
    if located.local is not None:
        local = located.local
        lines.append(f"state      {local['state']}" + (f" (tmux {local['tmux']})" if local["tmux"] else ""))
        lines.append(f"worktree   {local['worktree'] or 'none'}" + ("" if local["worktree_exists"] else " (gone)"))
        if local["transcript"]:
            lines.append(f"transcript {local['transcript']['state']}: {local['transcript']['reason']}")
    if located.liveness is not None:
        lines.append(f"liveness   {liveness_reading(located.liveness, f'{title}@{machine}')}")
    if located.reach is not None:
        rung = located.reach.get("rung") or located.reach.get("transport") or located.reach.get("primary")
        rung = None if "error" in located.reach else rung
        lines.append(f"reach      {rung or 'unavailable'}")
        command = (located.reach.get("send") or located.reach.get("command")) if rung else None
        if command:
            lines.append(f"send with  {command}")
    lines += [f"note       {note}" for note in located.notes]
    return lines


def _engine_and_title(session_name: str) -> tuple[str, str]:
    for engine in ENGINES:
        for form in (f"{engine}-r-", f"{engine}-"):
            if session_name.startswith(form):
                return engine, session_name[len(form) :]
    return "", ""


def _index_title(title: str) -> bool:
    head, _, tail = title.rpartition("-")
    return bool(head) and tail.isdigit()


def unregistered_sessions(projects_root: Path, held_titles: set[str]) -> list[dict]:
    """The sessions on this host that no registry row names: those named before the registry.

    Such a session has an index title (``{repo-alias}-{host-alias}-[{label}-]{N}``) and is
    proved by a worktree under ``<repo>/.worktrees/`` or a live tmux session. Each entry
    carries the command that resumes it, since no name tool can reach it by a first name.
    """
    found: dict[str, dict] = {}
    try:
        repos = sorted(path for path in projects_root.iterdir() if (path / ".worktrees").is_dir())
    except OSError:
        repos = []
    for repo in repos:
        try:
            children = sorted((repo / ".worktrees").iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and _index_title(child.name) and child.name not in held_titles:
                found.setdefault(
                    child.name,
                    {"title": child.name, "repo": repo.name, "worktree": str(child), "tmux": None, "engine": "c"},
                )
    for session_name in _tmux_sessions():
        engine, title = _engine_and_title(session_name)
        if title and _index_title(title) and title not in held_titles:
            entry = found.setdefault(
                title, {"title": title, "repo": None, "worktree": None, "tmux": None, "engine": engine}
            )
            entry["tmux"], entry["engine"] = session_name, engine
    for entry in found.values():
        entry["resume"] = f"ai {entry['engine']} {entry['title']} -r" + (
            f" -p {entry['repo']}" if entry["repo"] else ""
        )
    return sorted(found.values(), key=lambda entry: entry["title"])


def tip_age(registry: reg.Registry) -> str | None:
    if not isinstance(registry, reg.GitRegistry):
        return None
    result = registry._git("log", "-1", "--format=%ct", reg.PRIVATE_REF, check=False)
    try:
        stamp = int(result.stdout.decode().strip())
    except ValueError:
        return None
    age = datetime.now(UTC) - datetime.fromtimestamp(stamp, UTC)
    return f"{int(age.total_seconds() // 60)} min"
