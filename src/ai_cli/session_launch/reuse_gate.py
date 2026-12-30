"""Refuse a new session while a stopped one for the same client and repo can be resumed."""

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
from .. import name_registry, session_list_view, session_naming, session_peers, session_prune
from .. import session_run_state as state
from ..launch_reporter import LaunchReporter

OVERRIDE_OPTS = ("-O", "--new-session-override")
OVERRIDE_LOG = "new-session-overrides.jsonl"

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


def _command(engine: str, offer: Offer, project_prefix: str) -> str:
    argv = ["ai", engine, offer.title, "-p", project_prefix.lower(), "-r"]
    if offer.alias:
        argv += ["-m", offer.alias, "-R"]
    return shlex.join(argv)


def refusal(engine: str, project_prefix: str, offers: list[Offer], numbered: list[str], notes: list[str]) -> str:
    """The message a refused launch prints: what to resume, and when a new session is allowed."""
    client = session_list_view.CLIENTS[_CLIENT_IDS[engine]]
    lines = [
        f"No new session was started: {client} sessions for repo {project_prefix.lower()!r} can be resumed. "
        "Nothing was reserved or created.",
        "",
        "Resume one of these. A stopped session takes new work, so a new task is not a reason for a new session:",
    ]
    for offer in offers:
        where = f"on {offer.host}" if offer.alias else "on this machine"
        lines.append(f"  {_command(engine, offer, project_prefix)}    # {offer.status}, {where}")
    if numbered:
        lines += ["", f"Numbered sessions are never reused; retire them: {', '.join(numbered)}"]
    if notes:
        lines += ["", *notes]
    lines += [
        "",
        "A new session is allowed only when one of these is true:",
        "  - none of the sessions above fits this work",
        "  - every session above is busy, or should not take more work (for example one epic needs its own owner)",
        "  - the work must run on this machine and the sessions above are on another one",
        "  - a resume is broken: file the bug, give its id in the reason, bypass and go on; the bug still gets fixed",
        "  - the owner authorized a new session",
        _bypass("which one, in a sentence"),
    ]
    return "\n".join(lines)


def _bypass(what: str) -> str:
    return f'Then repeat your command with {"/".join(OVERRIDE_OPTS)} "<{what}>". The reason is recorded.'


def unlisted_refusal(error: str) -> str:
    """The message a refused launch prints when the session list cannot be read."""
    return "\n".join(
        [
            f"launch refused: no new session was started, the sessions that could be resumed cannot be listed ({error}). "
            "Nothing was reserved or created.",
            "",
            "To start a new session anyway, file the bug and give its id in the reason. The bug still gets fixed.",
            _bypass("why, with the bug id"),
        ]
    )


def _record_override(entry: dict) -> Path:
    path = _config.get_xdg_state_home() / OVERRIDE_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")
    return path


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
    """Exit 1 when a new session would be started although a stopped one can be resumed."""
    client = session_list_view.CLIENTS.get(_CLIENT_IDS.get(engine, ""))
    if client is None:
        return
    reason = override.strip()

    def allow(offered: list[str]) -> None:
        if dry_run:
            reporter.warning("session", f"new session override: {reason} (dry run, not recorded)")
            return
        path = _record_override(
            {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "client": _CLIENT_IDS[engine],
                "repo": project_prefix.lower(),
                "name": name,
                "remote": remote,
                "reason": reason,
                "offered": offered,
            }
        )
        reporter.warning("session", f"new session override recorded in {path}: {reason}")

    try:
        rows, _, local = _collect(config)
    except Exception as exc:
        if not reason:
            reporter.error("session", unlisted_refusal(type(exc).__name__))
            sys.exit(1)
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
    for row in sorted(rows, key=lambda row: (not here.matches(row.host), row.host, row.name)):
        title = _title(row)
        if (
            row.repo.casefold() not in repos
            or row.status in session_list_view.ACTIVE
            or row.cause in (_GONE_CAUSE, session_peers.UNREADABLE_CAUSE)
            or title.casefold() in active
            or _is_chief(title) != firstmate
        ):
            continue
        if _NUMBERED.search(title):
            numbered.add(title)
            continue
        alias = "" if here.matches(row.host) else _remote_alias(config, row.host)
        found.setdefault(title.casefold(), Offer(title, row.host, row.status, alias))
    peers = {offer.alias: "" for offer in found.values() if offer.alias}
    notes = []
    for alias in peers:
        peers[alias] = _peer_state(config, alias)
        if peers[alias] == "unreachable":
            notes.append(f"{alias} is unreachable; its sessions do not block this launch.")
        elif peers[alias] == "busy":
            notes.append(f"{alias} is under resource pressure; its sessions do not block a launch here.")
    offers = [offer for offer in found.values() if peers.get(offer.alias, "free") == "free"]
    if not offers:
        for note in notes:
            reporter.warning("session", note)
        return
    if not reason:
        reporter.error("session", refusal(engine, project_prefix, offers, sorted(numbered), notes))
        sys.exit(1)
    allow([offer.title for offer in offers])
