"""Read-only evidence of local writable rollout descriptors.

This is a point-in-time local observation, not a fleet-wide ownership census.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

from . import codex_rollouts

_CLOSED_SYSTEM_HELPERS = frozenset({"(sd-pam)", "chrome", "ssh-agent", "sshd", "sshd-session", "systemd"})


class Unavailable(Exception):
    """The local descriptor scan could not be completed safely."""


def _closed_system_helper(process: Path) -> bool:
    """The kernel keeps session, login and key helpers and a sandboxed Chrome closed even to their own user."""
    return (process / "comm").read_text(encoding="utf-8").strip() in _CLOSED_SYSTEM_HELPERS


def _darwin_writers(rollout: Path) -> set[int]:
    """Parse only complete per-descriptor access records from lsof."""
    result = subprocess.run(
        ["lsof", "-n", "-a", "-u", str(os.getuid()), "-F", "pfa", "--", str(rollout)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.stderr.strip() or result.returncode not in (0, 1):
        raise ValueError("lsof failed")
    if result.returncode == 1:
        if result.stdout:
            raise ValueError("lsof returned inconsistent results")
        return set()
    writers: set[int] = set()
    pid = None
    pending = False
    for line in result.stdout.splitlines():
        if line.startswith("p") and line[1:].isdecimal() and int(line[1:]) > 1 and not pending:
            pid = int(line[1:])
        elif line.startswith("f") and len(line) > 1 and pid is not None and not pending:
            pending = True
        elif line in ("ar", "aw", "au") and pending:
            if line != "ar" and pid is not None:
                writers.add(pid)
            pending = False
        else:
            raise ValueError("incomplete or unexpected lsof record")
    if pending or pid is None:
        raise ValueError("incomplete lsof record")
    return writers


def rollout_writers(home: Path, thread: str, *, proc: Path = Path("/proc")) -> set[int]:
    """Return local same-user PIDs with this exact rollout open for writing.

    An unreadable process or ambiguous rollout refuses, except a known system
    helper that never opens a rollout; absence cannot prove
    anything about another host or a server without an open descriptor.
    """
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        raise Unavailable("local rollout scan is unavailable on this platform")
    try:
        if str(uuid.UUID(thread)) != thread:
            raise ValueError("invalid thread")
        paths = codex_rollouts.paths(home / "sessions", thread)
        if len(paths) != 1:
            raise ValueError("rollout missing or ambiguous")
        target = paths[0].stat()
        if sys.platform == "darwin":
            writers = _darwin_writers(paths[0])
            after = paths[0].stat()
            if (after.st_dev, after.st_ino) != (target.st_dev, target.st_ino):
                raise ValueError("rollout changed during scan")
            return writers
        result: set[int] = set()
        for process in proc.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                for fd in (process / "fd").iterdir():
                    try:
                        opened = fd.stat()
                        if (opened.st_dev, opened.st_ino) != (target.st_dev, target.st_ino):
                            continue
                        info = (process / "fdinfo" / fd.name).read_text(encoding="ascii")
                        flags = [line.split()[1] for line in info.splitlines() if line.startswith("flags:")]
                        if len(flags) != 1:
                            raise ValueError("descriptor flags missing or ambiguous")
                        access = int(flags[0], 8) & os.O_ACCMODE
                        if access in (os.O_WRONLY, os.O_RDWR):
                            result.add(int(process.name))
                        elif access != os.O_RDONLY:
                            raise ValueError("unknown descriptor access mode")
                    except FileNotFoundError:
                        if fd.exists():
                            raise ValueError("descriptor remains but its flags cannot be read") from None
                        continue
            except FileNotFoundError:
                continue
            except PermissionError:
                if not _closed_system_helper(process):
                    raise
        after = paths[0].stat()
        if (after.st_dev, after.st_ino) != (target.st_dev, target.st_ino):
            raise ValueError("rollout changed during scan")
        return result
    except (OSError, ValueError, UnicodeError, IndexError, subprocess.TimeoutExpired) as exc:
        raise Unavailable("local rollout writers cannot be determined") from exc
