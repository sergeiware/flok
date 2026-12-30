"""Other hosts' sessions as reported by the ``[session_peers] command``.

The command prints a JSON array with one object per session: ``host``, ``name``,
``client``, ``state`` (``up``, ``down`` or ``retired``) and ``last_seen``, the ISO
8601 time with an offset at which its host was last heard from.

Depends on: session_list_view.py, session_prune.py
"""

import json
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import session_list_view, session_prune

TIMEOUT_SECONDS = 3
STALE_AFTER = timedelta(minutes=10)
UNREADABLE_CAUSE = "host not heard from"
_STATUSES = {"up": "running", "down": "stopped"}


class PeerError(Exception):
    """The command gave no usable answer."""


@dataclass(frozen=True)
class View:
    rows: list[session_list_view.Row]
    notes: list[str]
    unreadable: frozenset[str]


def configured(cfg: dict) -> bool:
    table = cfg.get("session_peers", {})
    return not isinstance(table, dict) or table.get("command", []) != []


def _run(cfg: dict) -> str:
    table = cfg.get("session_peers", {})
    argv = table.get("command") if isinstance(table, dict) else None
    if not isinstance(argv, list) or not all(isinstance(arg, str) and arg for arg in argv):
        raise PeerError("[session_peers] command must be a list of strings")
    with tempfile.TemporaryFile() as answer:
        try:
            done = subprocess.run(
                [str(Path(argv[0]).expanduser()), *argv[1:]],
                stdin=subprocess.DEVNULL,
                stdout=answer,
                stderr=subprocess.DEVNULL,
                timeout=TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise PeerError(f"the peer command did not answer within {TIMEOUT_SECONDS} seconds") from None
        except (OSError, ValueError) as exc:
            raise PeerError(f"the peer command could not be run ({type(exc).__name__})") from None
        if done.returncode:
            raise PeerError(f"the peer command exited with status {done.returncode}")
        answer.seek(0)
        return answer.read().decode("utf-8", errors="replace")


def _sessions(cfg: dict, canonical: Callable[[str], str]) -> dict[str, list[dict]]:
    try:
        listed = json.loads(_run(cfg))
    except json.JSONDecodeError:
        listed = None
    if not isinstance(listed, list) or not all(
        isinstance(row, dict) and isinstance(row.get("host"), str) and isinstance(row.get("name"), str)
        for row in listed
    ):
        raise PeerError("the peer command printed unreadable output")
    hosts: dict[str, list[dict]] = {}
    for row in listed:
        hosts.setdefault(canonical(row["host"]), []).append(row)
    return hosts


def _last_contact(sessions: list[dict]) -> datetime | None:
    stamps = []
    for row in sessions:
        try:
            stamp = datetime.fromisoformat(str(row.get("last_seen")))
        except ValueError:
            continue
        if stamp.tzinfo is not None:
            stamps.append(stamp)
    return max(stamps, default=None)


def _host_rows(host: str, sessions: list[dict], heard: bool) -> list[session_list_view.Row]:
    return [
        session_list_view.Row(
            host=host,
            name=row["name"],
            status=_STATUSES.get(str(row.get("state")), "unknown") if heard else "unknown",
            cause="" if heard else UNREADABLE_CAUSE,
            changed="",
            relaunch="",
            client_id=session_prune.client_for(row["name"], {"client": row.get("client")}),
        )
        for row in sessions
        if row.get("state") != "retired" and row["name"]
    ]


def view(cfg: dict, hosts: Iterable[str], canonical: Callable[[str], str], now: datetime) -> View:
    """The sessions on ``hosts``; a host that cannot be read is named, never shown as running or stopped."""
    wanted = sorted(hosts)
    if not wanted:
        return View([], [], frozenset())
    try:
        reported = _sessions(cfg, canonical)
    except PeerError as exc:
        return View([], [f"{exc}; sessions on {', '.join(wanted)} are unknown"], frozenset(wanted))
    rows, notes, unreadable = [], [], set()
    for host in wanted:
        sessions = reported.get(host)
        if sessions is None:
            unreadable.add(host)
            notes.append(f"{host}: not reported by the peer command; its sessions are unknown")
            continue
        seen = _last_contact(sessions)
        heard = seen is not None and now - seen <= STALE_AFTER
        contact = "at an unreadable time" if seen is None else f"{session_list_view.age_text(now - seen)} ago"
        note = f"{host}: last contact {contact}"
        if not heard:
            unreadable.add(host)
            note += "; its sessions are unknown"
        notes.append(note)
        rows += _host_rows(host, sessions, heard)
    return View(rows, notes, frozenset(unreadable))
