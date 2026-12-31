"""Follow the conversation a running Antigravity client has open: record it and name it.

The client holds ``presence/<conversation id>.lock`` open for the conversation on screen, and
keeps a conversation's title in ``annotations/<conversation id>.pbtxt``. It offers no way to
rename a conversation from outside its own process, so the name is typed as ``/rename``, only
into an idle pane whose input box is empty.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID

import portalocker
import psutil

from . import agy_session, codex_session
from .background_attach import _OSC_SEQUENCE, _SGR_SEQUENCE, _typed_text
from .session_clients import PRESENT, Antigravity

POLL_SECONDS = 2.0
RETRY_SECONDS = 30.0
MAX_ATTEMPTS = 3
_TITLE_RE = re.compile(r'(?:^|\s)title:\s*"((?:[^"\\]|\\.)*)"')
_BUSY_RE = re.compile("[\u2800-\u28ff]")


def _open_paths(process: psutil.Process) -> list[str]:
    descriptors = Path("/proc") / str(process.pid) / "fd"
    if not descriptors.is_dir():
        return [item.path for item in process.open_files()]
    paths = []
    for descriptor in descriptors.iterdir():
        with contextlib.suppress(OSError):
            paths.append(str(descriptor.readlink()))
    return paths


def open_conversations(owner_pid: int, store: Path) -> tuple[int, set[str]]:
    """The process nearest ``owner_pid`` that holds a presence lock, and the conversations it holds.

    Only the nearest one counts: an agent's own commands may run further Antigravity clients.
    """
    presence = store.resolve() / "presence"
    level = [psutil.Process(owner_pid)]
    while level:
        for process in level:
            held = set()
            with contextlib.suppress(psutil.Error, OSError):
                for raw in _open_paths(process):
                    path = Path(raw)
                    if path.parent == presence and path.suffix == ".lock":
                        with contextlib.suppress(ValueError):
                            held.add(str(UUID(path.stem)))
            if held:
                return process.pid, held
        children = []
        for process in level:
            with contextlib.suppress(psutil.Error):
                children.extend(process.children())
        level = children
    return owner_pid, set()


def _seen_by(pid: int, path: Path) -> Path:
    """``path`` as the client process sees it, which differs inside a confined launch."""
    view = Path("/proc") / str(pid) / "root"
    return view / path.relative_to(path.anchor) if view.is_dir() else path


def _is_subagent(store: Path, conversation: str) -> bool:
    database = store / "conversation_summaries.db"
    if not database.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=2.0)) as connection:
            row = connection.execute(
                "SELECT parent_conversation_id FROM conversation_summaries WHERE conversation_id = ?",
                (conversation,),
            ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


def read_title(store: Path, conversation: str) -> str | None:
    try:
        text = (store / "annotations" / f"{conversation}.pbtxt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = _TITLE_RE.search(text)
    return re.sub(r"\\(.)", r"\1", found[1]) if found else None


def _input_box(screen: str) -> tuple[str, list[str], list[str]] | None:
    """``(typed text, rows above, rows below)`` of the input box between the two lowest rules."""
    rows = [
        (plain, raw)
        for raw in screen.splitlines()
        if (plain := _SGR_SEQUENCE.sub("", _OSC_SEQUENCE.sub("", raw)).strip())
    ]
    rules = [index for index, (plain, _) in enumerate(rows) if len(plain) >= 10 and set(plain) <= {"\u2500"}]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2], rules[-1]
    box = rows[top + 1 : bottom]
    if len(box) != 1 or not box[0][0].startswith(">"):
        return None
    typed = _typed_text(box[0][1]).strip().removeprefix(">").strip()
    return typed, [plain for plain, _ in rows[:top]], [plain for plain, _ in rows[bottom + 1 :]]


def _capture(pane: str) -> str | None:
    shown = codex_session._tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}")
    if shown is None or shown.returncode != 0 or shown.stdout.strip() != "0":
        return None
    captured = codex_session._tmux("capture-pane", "-e", "-p", "-t", pane)
    return captured.stdout if captured is not None and captured.returncode == 0 else None


def idle_transcript(pane: str) -> list[str] | None:
    """The rows above an empty input box of an idle client, or None when typing is not safe.

    A menu or picker drawn under the box takes the keys instead of the box.
    """
    screen = _capture(pane)
    box = _input_box(screen) if screen is not None else None
    if box is None:
        return None
    typed, above, below = box
    if typed or len(below) > 3 or any("Keyboard:" in row for row in below):
        return None
    return None if any(_BUSY_RE.search(row) for row in above[-6:]) else above


def type_rename(pane: str, name: str) -> None:
    command = f"/rename {name}"
    typed = codex_session._tmux("send-keys", "-t", pane, "-l", command)
    if typed is None or typed.returncode != 0:
        return
    time.sleep(codex_session.SUBMIT_SETTLE_SECONDS)
    screen = _capture(pane)
    box = _input_box(screen) if screen is not None else None
    if box is not None and box[0] == command:
        codex_session._tmux("send-keys", "-t", pane, "Enter")


class Follower:
    """One launch's view of its client; :meth:`step` is cheap enough to call from a poll loop."""

    def __init__(self, record: Path, token: str, owner_pid: int, name: str, pane: str) -> None:
        self.record = record
        self.token = token
        self.owner_pid = owner_pid
        self.name = name if name.isprintable() else ""
        self.pane = pane
        self.store = Antigravity().store_root()
        self.due = 0.0
        self.held: set[str] = set()
        self.current: str | None = None
        self.seen: str | None = None
        self.probe_due = 0.0
        self.probed: str | None = None
        self.transcript: tuple[str, list[str]] | None = None
        self.attempts: dict[str, tuple[int, float]] = {}

    def step(self) -> bool:
        """Name and record the open conversation; True when the slot record changed."""
        if time.monotonic() < self.due:
            return False
        self.due = time.monotonic() + POLL_SECONDS
        try:
            return self._step()
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            psutil.Error,
            sqlite3.Error,
            subprocess.SubprocessError,
            portalocker.LockException,
        ):
            return False

    def _step(self) -> bool:
        pid, held = open_conversations(self.owner_pid, self.store)
        view = _seen_by(pid, self.store)
        held = {conversation for conversation in held if not _is_subagent(view, conversation)}
        acquired = held - self.held
        self.held = held
        if len(held) == 1:
            self.current = next(iter(held))
        elif len(acquired) == 1:
            self.current = next(iter(acquired))
        conversation = self.current
        if conversation not in held or conversation in agy_session._owned_conversations(self.record):
            self.seen = None
            return False
        settled = conversation == self.seen
        self.seen = conversation
        self._name(view, conversation)
        return settled and self._remember(conversation)

    def _name(self, store: Path, conversation: str) -> None:
        if not self.name or not self.pane:
            return
        if read_title(store, conversation) == self.name:
            self.attempts.pop(conversation, None)
            return
        count, last = self.attempts.get(conversation, (0, -RETRY_SECONDS))
        if count >= MAX_ATTEMPTS or time.monotonic() - last < RETRY_SECONDS:
            return
        above = idle_transcript(self.pane)
        previous, self.transcript = self.transcript, None if above is None else (conversation, above)
        if above is None or previous != self.transcript:
            return
        self.attempts[conversation] = (count + 1, time.monotonic())
        type_rename(self.pane, self.name)

    def _resumable(self, cwd: Path, conversation: str) -> tuple[bool, str | None]:
        """Whether a relaunch could open ``conversation``, and from which other workspace."""
        client = Antigravity()
        if client.probe_conversation(cwd, conversation).state == PRESENT:
            return True, None
        for row, paths, _, _ in client._read_db_rows():
            if row == conversation:
                for path in paths:
                    if client.probe_conversation(Path(path), conversation).state == PRESENT:
                        return True, str(Path(path).resolve())
        return False, None

    def _remember(self, conversation: str) -> bool:
        with (
            portalocker.Lock(str(agy_session._registry_lock_path(self.record)), timeout=5),
            portalocker.Lock(str(self.record) + ".lock", timeout=5),
        ):
            doc = agy_session._read(self.record)
            if doc["in_flight"]["token"] != self.token or doc["phase"] != "confirmed":
                return False
            switched = doc["conversation_id"] != conversation
            if not switched and doc["result"] == "confirmed" and doc.get("followed"):
                return False
            if switched or doc["result"] == "live-only":
                if not switched and self.probed == conversation and time.monotonic() < self.probe_due:
                    return False
                self.probed, self.probe_due = conversation, time.monotonic() + RETRY_SECONDS
                present, elsewhere = self._resumable(Path(doc["cwd"]), conversation)
                transcript = None if switched else doc["transcript_path"]
                if present:
                    doc["resumable"] = {"conversation_id": conversation, "transcript_path": transcript}
                    if elsewhere:
                        doc["adopted_from"] = elsewhere
                    elif switched:
                        doc.pop("adopted_from", None)
                elif not switched and doc.get("followed"):
                    return False
                if switched:
                    doc["in_flight"]["confirmed"] = True
                doc.update(
                    conversation_id=conversation,
                    transcript_path=transcript,
                    result="confirmed" if present else "live-only",
                )
            doc["followed"] = True
            agy_session._write(self.record, doc)
        return True


def register_in_background() -> None:
    from .session_register import register

    threading.Thread(target=register, args=("agy",), name="agy-follow-register", daemon=True).start()
