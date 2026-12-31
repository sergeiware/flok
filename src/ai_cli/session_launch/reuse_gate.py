"""Refuse a new session while one for the same client and repo can be resumed.

A person gets past it with a reason. An AI session gets past it only with the owner's own checked
words asking for a new one, or when this tool recorded that every resume on offer failed.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from .. import config as _config
from .. import firstmate as _firstmate
from .. import name_registry, session_list_view, session_naming, session_peers, session_prune, transcript_restore
from .. import output as _out
from .. import session as _session
from .. import session_run_state as state
from ..launch_reporter import LaunchReporter
from ..output import Untagged
from . import conversation as _conversation
from . import slug_gate as _slug_gate

OVERRIDE_OPTS = ("-O", "--new-session-override")
OVERRIDE_LOG = "new-session-overrides.jsonl"
RESUME_LOG = "resume-attempts.jsonl"

_CLIENT_IDS = {"c": "claude", "g": "antigravity", "cx": "codex", "p": "pi"}
_GONE_CAUSE = "no local session evidence"
_NUMBERED = re.compile(r"(?:^|-)\d+$")
_BUSY_EXIT = 2
_UNREACHABLE_EXIT = 255
_PROBE_TIMEOUT_SECONDS = 60


class Offer(NamedTuple):
    title: str
    host: str
    status: str
    alias: str
    """The remote-machine alias that reaches the session, empty on this machine."""
    changed: str = ""
    conversation: bool = False


def _title(row: session_list_view.Row) -> str:
    return state.canonical_name(row.name)


def _names(title: str, requested: str) -> bool:
    title, requested = title.casefold(), state.canonical_name(requested).casefold()
    return title == requested or title.endswith(f"-{requested}")


def _is_chief(title: str) -> bool:
    words = set(title.casefold().split("-"))
    return any(segment.casefold() in words for segment in _firstmate._session_segments() if segment)


def _collect(config: dict) -> tuple[list[session_list_view.Row], list[str], str]:
    from .. import session_commands, session_registry

    view = session_list_view.settings(config)
    scope, _ = session_list_view.effective_scope(config.get("machine", {}), "group")
    doc = session_registry.load_registry()
    runtime_records, records = session_commands.runtime_session_records(doc)
    return session_commands.collect_session_rows(config, view, doc, runtime_records, records, scope)


def _renamed_to(name: str) -> list[str]:
    """The current titles of the renamed sessions ``name`` used to call."""
    try:
        catalog = name_registry.discover().registry
        if catalog is None:
            return []
        snapshot = session_prune.catalog_snapshot(catalog, refresh=False)
        return [
            str(chain[-1]["new_title"])
            for old in snapshot.migrations
            if _names(old, name) and (chain := name_registry.rename_chain(snapshot, old))
        ]
    except (name_registry.RegistryError, OSError, ValueError):
        return []


def _remote_alias(config: dict, host: str) -> str:
    remote = config.get("remote", {})
    machines = remote.get("machines", {}) if isinstance(remote, dict) else {}
    for alias in machines:
        try:
            machine = _config.get_remote_machine(config, alias)
        except _config.RemoteMachineError:
            continue
        if host in (alias, machine.get("host_id")):
            return alias
    return host


def _peer_state(config: dict, alias: str) -> str:
    """``busy``, ``unreachable`` or ``free`` for the machine ``alias`` reaches."""
    settings = config.get("sessions_reuse", {})
    command = str(settings.get("busy_command") or "true")
    try:
        machine = _config.get_remote_machine(config, alias)
    except _config.RemoteMachineError:
        return "free"
    host, ssh = machine.get("host"), shutil.which("ssh")
    if not host or not ssh:
        return "free"
    argv = [ssh, "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-p", str(machine.get("port", 22))]
    if machine.get("identity_file"):
        argv += ["-i", str(Path(machine["identity_file"]).expanduser())]
    shell = str(settings.get("shell") or "bash")
    argv += [f"{machine.get('user', 'ubuntu')}@{host}", f"{shell} -l -c {shlex.quote(command)}"]
    try:
        code = subprocess.run(argv, capture_output=True, timeout=_PROBE_TIMEOUT_SECONDS, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return "unreachable"
    return {_BUSY_EXIT: "busy", _UNREACHABLE_EXIT: "unreachable"}.get(code, "free")


def _command(engine: str, offer: Offer, project_prefix: str, *, agent: bool) -> str:
    if offer.status in session_list_view.ACTIVE:
        return shlex.join(["ai", "locate-session", offer.title])
    argv = ["ai", engine, offer.title, "-p", project_prefix.lower(), "-r"]
    if agent:
        argv.append("--detached")
    if offer.alias:
        argv += ["-m", offer.alias, "-R"]
    return shlex.join(argv)


def _described(offer: Offer) -> str:
    where = f"on {offer.host}" if offer.alias else "on this machine"
    if offer.status in session_list_view.ACTIVE:
        return f"{offer.status}, {where}: do not start another; this prints how to send it the work"
    return f"{offer.status}, {where}"


_NEW_NEEDS_OWNER = "Run that. A new session needs the owner's own words asking for a NEW one."


def refusal(
    engine: str,
    project_prefix: str,
    offers: list[Offer],
    numbered: list[str],
    notes: list[str],
    *,
    agent: bool,
    problem: str = "",
) -> tuple[str, str]:
    """What a refused launch prints: the command to run, alone, then why nothing was started."""
    client = session_list_view.CLIENTS[_CLIENT_IDS[engine]]
    best = offers[0]
    lines = [_NEW_NEEDS_OWNER]
    if problem:
        lines.append(f"{OVERRIDE_OPTS[0]} was not accepted: {problem}")
    lines.append(
        f"No new session was started and nothing was reserved or created: {client} sessions for repo "
        f"{project_prefix.lower()!r} exist. The first is {best.title} ({_described(best)})."
    )
    if offers[1:]:
        lines.append("Others:")
        lines += [f"  {_command(engine, o, project_prefix, agent=agent)}    # {_described(o)}" for o in offers[1:]]
    if numbered:
        lines.append(f"Numbered sessions are never reused; retire them: {', '.join(numbered)}")
    lines += notes
    if not agent:
        lines.append(_person_bypass("why"))
    return _command(engine, best, project_prefix, agent=agent), "\n".join(lines)


def _person_bypass(what: str) -> str:
    return (
        f'At a terminal you can instead repeat your command with {"/".join(OVERRIDE_OPTS)} "<{what}>". '
        "The reason is recorded."
    )


def unlisted_refusal(error: str, *, agent: bool, problem: str = "") -> tuple[str, str]:
    """What a refused launch prints when the session list cannot be read."""
    lines = [_NEW_NEEDS_OWNER]
    if problem:
        lines.append(f"{OVERRIDE_OPTS[0]} was not accepted: {problem}")
    lines.append(
        f"No new session was started: the sessions that could be resumed cannot be listed ({error}). "
        "Nothing was reserved or created."
    )
    if not agent:
        lines.append(_person_bypass("why, with the bug id"))
    return "ai sessions list", "\n".join(lines)


def _refuse(reporter: LaunchReporter, message: tuple[str, str]) -> None:
    command, why = message
    _out.raw(Untagged.SHELL_COMMAND, command, err=True)
    reporter.error("session", why)
    sys.exit(1)


def _state_log(name: str) -> Path:
    path = _config.get_xdg_state_home() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _entries(name: str) -> list[dict]:
    entries = []
    try:
        text = (_config.get_xdg_state_home() / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _append(name: str, entry: dict) -> Path:
    path = _state_log(name)
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"at": datetime.now(UTC).isoformat(timespec="seconds"), **entry}) + "\n")
    return path


def record_resume(engine: str, title: str, error: str) -> None:
    """Record how a resume this tool tried went; an empty ``error`` means it can go ahead."""
    client = _CLIENT_IDS.get(engine)
    if client is None or (not error and title.casefold() not in _failed_resumes(client)):
        return
    _append(RESUME_LOG, {"client": client, "title": title, "error": error})


def _failed_resumes(client: str) -> set[str]:
    """The sessions whose latest resume on this machine failed."""
    latest = {
        str(entry.get("title", "")).casefold(): bool(entry.get("error"))
        for entry in _entries(RESUME_LOG)
        if entry.get("client") == client
    }
    return {title for title, failed in latest.items() if failed}


def _approval_problem(config: dict, task: str) -> str:
    if any(entry.get("task") == task for entry in _entries(OVERRIDE_LOG)):
        return f"{task} already allowed one new session; a second needs the owner's words again."
    return _slug_gate.approval_problem(
        config,
        section="sessions_reuse",
        task=task,
        option=OVERRIDE_OPTS[0],
        args=[],
        what="a new session",
    )


def _conversation_here(engine: str, title: str, repo_root: Path | None) -> bool:
    try:
        found = _conversation.lookup(engine, title, repo_root)
    except (OSError, ValueError):
        return False
    return found is not None and found.here


def _best_first(engine: str, offers: list[Offer]) -> list[Offer]:
    """Stopped before running, then this machine, a conversation at hand and the latest use."""
    try:
        repo_root = _session.detect_repo_root()
    except (RuntimeError, OSError):
        repo_root = None
    offers = [
        offer._replace(conversation=not offer.alias and _conversation_here(engine, offer.title, repo_root))
        for offer in offers
    ]
    offers.sort(key=lambda offer: offer.changed, reverse=True)
    offers.sort(key=lambda offer: (offer.status in session_list_view.ACTIVE, bool(offer.alias), not offer.conversation))
    return offers


def require_conversation(
    engine: str, title: str, repo_root: Path | None, *, dry_run: bool, reporter: LaunchReporter
) -> None:
    """Exit 1 unless the conversation ``-r`` resumes is here or restored; record which."""
    try:
        _conversation.ensure_local(engine, title, repo_root, dry_run=dry_run, reporter=reporter)
    except transcript_restore.TranscriptRestoreError as exc:
        if not dry_run:
            record_resume(engine, title, str(exc))
        reporter.error("resume", str(exc))
        sys.exit(1)
    if not dry_run:
        record_resume(engine, title, "")


def require_reuse(
    *,
    engine: str,
    name: str,
    project: str,
    project_prefix: str,
    config: dict,
    override: str,
    firstmate: bool,
    remote: bool,
    dry_run: bool,
    reporter: LaunchReporter,
) -> None:
    """Exit 1 when a new session would be started although an existing one can be resumed."""
    client = session_list_view.CLIENTS.get(_CLIENT_IDS.get(engine, ""))
    if client is None:
        return
    reason = override.strip()
    agent = _slug_gate.parent_agent()

    def allow(offered: list[str]) -> None:
        if dry_run:
            reporter.warning("session", f"new session override: {reason} (dry run, not recorded)")
            return
        path = _append(
            OVERRIDE_LOG,
            {
                "client": _CLIENT_IDS[engine],
                "repo": project_prefix.lower(),
                "name": name,
                "remote": remote,
                "reason": reason,
                "offered": offered,
                **({"task": reason, "launched_by": agent} if agent else {}),
            },
        )
        reporter.warning("session", f"new session override recorded in {path}: {reason}")

    try:
        rows, _, local = _collect(config)
    except Exception as exc:
        problem = _approval_problem(config, reason) if agent and reason else ""
        if not reason or problem:
            _refuse(reporter, unlisted_refusal(type(exc).__name__, agent=bool(agent), problem=problem))
        allow([])
        return
    rows = [row for row in rows if row.client == client]
    if name and any(_names(_title(row), wanted) for row in rows for wanted in [name, *_renamed_to(name)]):
        return
    here = session_naming.machine_identity(local)
    repos = {value.casefold() for value in (project, project_prefix) if value}
    active = {_title(row).casefold() for row in rows if row.status in session_list_view.ACTIVE}
    numbered: set[str] = set()
    found: dict[str, Offer] = {}
    failed = _failed_resumes(_CLIENT_IDS[engine]) if agent else set()
    ordered = sorted(
        rows,
        key=lambda row: (row.status not in session_list_view.ACTIVE, not here.matches(row.host), row.host, row.name),
    )
    for row in ordered:
        title = _title(row)
        running = row.status in session_list_view.ACTIVE
        if (
            row.repo.casefold() not in repos
            or row.cause in (_GONE_CAUSE, session_peers.UNREADABLE_CAUSE)
            or (not agent and (running or title.casefold() in active))
            or _is_chief(title) != firstmate
        ):
            continue
        if _NUMBERED.search(title):
            numbered.add(title)
            continue
        local_row = here.matches(row.host)
        if local_row and not running and title.casefold() in failed:
            continue
        alias = "" if local_row else _remote_alias(config, row.host)
        found.setdefault(title.casefold(), Offer(title, row.host, row.status, alias, row.changed))
    peers = {offer.alias: "" for offer in found.values() if offer.alias}
    notes = []
    for alias in peers:
        peers[alias] = _peer_state(config, alias)
        if peers[alias] == "unreachable":
            notes.append(f"{alias} is unreachable; its sessions do not block this launch.")
        elif peers[alias] == "busy" and not agent:
            notes.append(f"{alias} is under resource pressure; its sessions do not block a launch here.")
    usable = {"free", "busy"} if agent else {"free"}
    offers = [offer for offer in found.values() if peers.get(offer.alias, "free") in usable]
    if not offers:
        if failed:
            reporter.warning("session", "no session is offered: the resume of each was tried here and failed.")
        for note in notes:
            reporter.warning("session", note)
        return
    offers = _best_first(engine, offers)
    problem = _approval_problem(config, reason) if agent and reason else ""
    if not reason or problem:
        _refuse(
            reporter,
            refusal(engine, project_prefix, offers, sorted(numbered), notes, agent=bool(agent), problem=problem),
        )
    allow([offer.title for offer in offers])
