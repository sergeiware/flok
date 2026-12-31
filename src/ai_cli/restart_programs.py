"""Which generated programs a running session may be restarted from."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shlex
from pathlib import Path

RESTART_PROTOCOL = 1
"""Raise only when the protocol between supervisor, child and restart changes."""

_TOOL_FLAG = re.compile(r"""(?<= )--disallowedTools ('[^'\n]*'|[^\s'"]+)(?= |$)""")
_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.*-]*")


def _records_path(script_path: Path) -> Path:
    return script_path.parent.parent / "session-programs" / f"{script_path.stem}.json"


def _digest(program: str) -> str:
    from .session_restart import _normalize_program

    return hashlib.sha256(_normalize_program(program).encode("utf-8")).hexdigest()


def _records(script_path: Path) -> dict:
    try:
        records = json.loads(_records_path(script_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return records if isinstance(records, dict) else {}


def record_program(script_path: Path, program: str) -> None:
    """Add a generated program to the session's records, keeping those still running."""
    from .session_restart import _atomic_json

    with contextlib.suppress(OSError):
        _atomic_json(_records_path(script_path), _records(script_path) | {_digest(program): RESTART_PROTOCOL})


def recorded_protocol(script_path: Path, program: str) -> object:
    """The restart protocol recorded when this program was generated, or None."""
    return _records(script_path).get(_digest(program))


def running_disallowed_tools(program: str) -> list[str] | None:
    """The tool list a program's Claude launches pass; None when it is not one quoted list."""
    launches = [line for line in program.splitlines() if "run_agent claude " in line]
    if not any("--disallowedTools" in line for line in launches):
        return []
    words = {word for line in launches for word in _TOOL_FLAG.findall(line)}
    if len(words) != 1:
        return None
    word = words.pop()
    names = word.strip("'").split(",")
    if shlex.quote(",".join(names)) != word or not all(_TOOL_NAME.fullmatch(name) for name in names):
        return None
    return names
