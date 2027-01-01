"""End a throwaway probe session once nobody is left to use it.

A probe is ended only when no terminal is attached and the process that launched it
is gone. A probe launched before launchers were recorded is ended only when no
terminal is attached and it has no turn in progress: its client never started a
conversation, or the last Codex turn finished.
"""

import contextlib
import json
import logging
import os
import signal
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import tmux_binary
from .session_adopt import AdoptionError
from .session_launch.slug_gate import _AGENT_PROCESSES, _process_words

LOGGER = logging.getLogger(__name__)
_CONVERSATION_KEYS = {"cx": ("codex", "thread_id"), "g": ("agy", "conversation_id")}
_EXIT_WAIT_SECONDS = 10


@dataclass(frozen=True)
class Probe:
    session_id: str
    session: str
    title: str
    repo: Path | None
    abandoned: bool
    reason: str


def launcher_identity() -> dict[str, float] | None:
    """The agent client that asked for this launch, else the leader of the session that ran ``ai``."""
    if not hasattr(os, "getsid"):
        return None
    try:
        for parent in psutil.Process().parents():
            with contextlib.suppress(psutil.Error, OSError, SystemError):
                if _AGENT_PROCESSES & _process_words(parent):
                    return {"pid": parent.pid, "started": parent.create_time()}
        leader = psutil.Process(os.getsid(0))
        if leader.pid == os.getpid():
            return None
        return {"pid": leader.pid, "started": leader.create_time()}
    except (psutil.Error, OSError, SystemError):
        return None


def launcher_record(state_home: Path, session: str) -> dict:
    """The launcher entry of a probe's metadata.

    A script regenerated for a running probe keeps what that probe has, including
    no entry at all. A new launch always has one, None when it cannot be told.
    """
    meta = _read(state_home / f"session-meta-{session}.json")
    if meta is not None and _is_running(session):
        return {"launcher": meta["launcher"]} if "launcher" in meta else {}
    return {"launcher": launcher_identity()}


def _is_running(session: str) -> bool:
    if os.environ.get("AI_TMUX_SESSION") == session:
        return True
    try:
        _tmux(["has-session", "-t", f"={session}"])
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False
    return True


def _read(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _launcher_gone(launcher: object) -> bool:
    if not isinstance(launcher, dict):
        return False
    pid, started = launcher.get("pid"), launcher.get("started")
    if not isinstance(pid, int) or not isinstance(started, float):
        return False
    try:
        process = psutil.Process(pid)
        return process.status() == psutil.STATUS_ZOMBIE or abs(process.create_time() - started) > 1.0
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


def _judge(state_home: Path, session: str, meta: dict, attached: bool) -> tuple[bool, str]:
    if attached:
        return False, "a terminal is attached"
    if "launcher" in meta:
        if _launcher_gone(meta["launcher"]):
            return True, "its launcher is gone"
        return False, "its launcher is still running or unknown"
    keys = _CONVERSATION_KEYS.get(str(meta.get("engine")))
    record = _read(state_home / "sessions" / f"{session}.{keys[0]}.json") if keys else None
    if keys and record is not None and keys[1] in record and record[keys[1]] is None:
        return True, "no launcher was recorded and no conversation ever started"
    if record is not None and _last_turn_finished(record.get("rollout_path")):
        return True, "no launcher was recorded and its last turn finished"
    return False, "no launcher was recorded and a turn may be in progress"


def _last_turn_finished(rollout: object) -> bool:
    if not isinstance(rollout, str):
        return False
    last = None
    try:
        with Path(rollout).open(encoding="utf-8") as lines:
            for line in lines:
                if '"task_' not in line and '"turn_aborted"' not in line:
                    continue
                row = json.loads(line)
                kind = (row.get("payload") or {}).get("type")
                if row.get("type") == "event_msg" and kind in ("task_started", "task_complete", "turn_aborted"):
                    last = kind
    except (OSError, ValueError, AttributeError):
        return False
    return last in ("task_complete", "turn_aborted")


def _tmux(args: Sequence[str]) -> str:
    result = subprocess.run([*tmux_binary.command(), *args], capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        if args[0] == "list-sessions" and ("no server running" in result.stderr or "error connecting" in result.stderr):
            return ""
        raise RuntimeError(f"tmux {args[0]} failed")
    return result.stdout


def probes(state_home: Path) -> list[Probe]:
    """Every running probe session, each with whether it is abandoned and why."""
    if tmux_binary.which() is None:
        return []
    found = []
    for line in _tmux(["list-sessions", "-F", "#{session_id}\t#{session_attached}\t#{session_name}"]).splitlines():
        session_id, attached, session = line.split("\t", 2)
        meta = _read(state_home / f"session-meta-{session}.json")
        if not meta or meta.get("probe") is not True:
            continue
        abandoned, reason = _judge(state_home, session, meta, attached != "0")
        repo = Path(meta["probe_repo"]) if meta.get("probe_repo") else None
        found.append(Probe(session_id, session, str(meta.get("ai_name") or session), repo, abandoned, reason))
    return found


def _pane_processes(session_id: str) -> list[psutil.Process]:
    processes = []
    for pid in _tmux(["list-panes", "-s", "-t", session_id, "-F", "#{pane_pid}"]).split():
        try:
            pane = psutil.Process(int(pid))
            processes += [pane, *pane.children(recursive=True)]
        except psutil.Error:
            continue
    return processes


def end(probe: Probe, retire: Callable[[Path, str], object]) -> str:
    """Ask one abandoned probe's supervisor to exit, then retire its worktree if that is safe."""
    if not _still_detached(probe):
        return "kept: it changed or a terminal attached first"
    processes = []
    with contextlib.suppress(RuntimeError):
        processes = _pane_processes(probe.session_id)
        for pid in _tmux(["list-panes", "-s", "-t", probe.session_id, "-F", "#{pane_pid}"]).split():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGTERM)
    psutil.wait_procs(processes, timeout=_EXIT_WAIT_SECONDS)
    if _still_detached(probe):
        with contextlib.suppress(RuntimeError):
            _tmux(
                [
                    "if-shell",
                    "-F",
                    "-t",
                    probe.session_id,
                    f"#{{&&:#{{==:#{{session_attached}},0}},#{{==:#{{session_name}},{probe.session}}}}}",
                    f"kill-session -t '{probe.session_id}'",
                ]
            )
        psutil.wait_procs(processes, timeout=_EXIT_WAIT_SECONDS)
    if _listed(probe.session_id, probe.session) is not None:
        return "kept: a terminal attached first"
    if probe.repo is None:
        return "ended; no repository recorded, worktree kept"
    try:
        retire(probe.repo, probe.title)
    except (AdoptionError, ValueError, RuntimeError, OSError) as exc:
        return f"ended; worktree kept: {exc}"
    return "ended; worktree retired"


def _listed(session_id: str, session: str) -> str | None:
    """The attached-client count of that exact session, or None when it is gone."""
    listing = _tmux(["list-sessions", "-F", "#{session_id}\t#{session_attached}\t#{session_name}"])
    for line in listing.splitlines():
        found_id, attached, name = line.split("\t", 2)
        if found_id == session_id and name == session:
            return attached
    return None


def _still_detached(probe: Probe) -> bool:
    return _listed(probe.session_id, probe.session) == "0"


def _retire(repo: Path, title: str) -> object:
    from .session_retire import retire_session

    return retire_session(repo, title)


def end_abandoned(state_home: Path, retire: Callable[[Path, str], object] = _retire) -> list[tuple[str, str]]:
    """End every abandoned probe; one that cannot be ended does not stop the others."""
    ended = []
    for probe in probes(state_home):
        if not probe.abandoned or probe.session == os.environ.get("AI_TMUX_SESSION"):
            continue
        try:
            outcome = end(probe, retire)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            outcome = f"failed: {exc}"
        LOGGER.warning("probe_reaper session=%s reason=%s outcome=%s", probe.session, probe.reason, outcome)
        ended.append((probe.session, outcome))
    return ended
