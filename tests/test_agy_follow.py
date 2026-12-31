"""A fake Antigravity TUI in a real tmux pane, launched through the real launch trampoline."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from process_wait import scaled

from tests import conftest as suite_conftest

pytestmark = pytest.mark.real_tmux

SLOT = "g-myrepo-1"
NAME = "myrepo-1"

FAKE_AGY = r"""
import json, os, subprocess, sys, uuid
from contextlib import closing
from pathlib import Path
import sqlite3

if sys.argv[1:] == ["--version"]:
    print("1.6.7")
    sys.exit(0)
store = Path.home() / ".gemini" / "antigravity-cli"
log = Path(os.environ["AI_CLI_FAKE_LOG"])


def note(**entry):
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


held = None
current = None


def persist(cid):
    (store / "conversations" / (cid + ".db")).touch()
    with closing(sqlite3.connect(store / "conversation_summaries.db")) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO conversation_summaries VALUES (?, ?, '', '2026-01-01 00:00:00+00:00', '')",
            (cid, json.dumps([Path.cwd().as_uri()])),
        )


def switch(cid):
    global held, current
    previous = held
    held = (store / "presence" / (cid + ".lock")).open("a")
    current = cid
    if previous:
        previous.close()
    note(open=cid)


def draw(busy):
    rule = "\u2500" * 60
    sys.stdout.write("\x1b[2J\x1b[H")
    sys.stdout.write(("\u28ef Running command...\n" if busy else "ready\n") + rule + "\n> ")
    sys.stdout.write("\x1b7\n" + rule + "\nstatus\x1b8")
    sys.stdout.flush()


note(argv=sys.argv[1:])
if "--conversation" in sys.argv:
    switch(sys.argv[sys.argv.index("--conversation") + 1])
else:
    switch(str(uuid.uuid4()))
    persist(current)
    from ai_cli.agy_session import PLUGIN_REL_DIR

    hooks = json.loads((Path.home() / PLUGIN_REL_DIR / "hooks.json").read_text())
    event = dict(hookEventName="SessionStart", conversationId=current, cwd=os.getcwd())
    subprocess.run(
        hooks["ai-cli-slot-confirm"]["SessionStart"][0]["command"],
        shell=True, input=json.dumps(event), text=True, capture_output=True, check=True, timeout=30,
    )
busy = False
draw(busy)
for line in sys.stdin:
    text = line.rstrip("\n")
    note(line=text, conversation=current)
    if text == "/exit":
        break
    if text.startswith("/rename "):
        (store / "annotations" / (current + ".pbtxt")).write_text('title:"%s" marked_as_unread:false\n' % text[8:])
    elif text.startswith("/new"):
        switch(str(uuid.uuid4()))
        if text != "/new empty":
            persist(current)
    elif text.startswith("/resume "):
        switch(text[8:])
    elif text in ("busy", "idle"):
        busy = text == "busy"
    draw(busy)
"""


class Session:
    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.store = self.home / ".gemini" / "antigravity-cli"
        for name in ("conversations", "presence", "annotations"):
            (self.store / name).mkdir(parents=True)
        (self.store / "antigravity-oauth-token").write_text("placeholder", encoding="utf-8")
        with closing(sqlite3.connect(self.store / "conversation_summaries.db")) as db, db:
            db.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, "
                "title TEXT, last_modified_time TEXT, parent_conversation_id TEXT)"
            )
        self.repo = root / "myrepo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "init",
            ],
            check=True,
        )
        self.worktree = self.repo / ".worktrees" / NAME
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", str(self.worktree)], check=True)
        binaries = root / "bin"
        binaries.mkdir()
        for name, source in {"agy": FAKE_AGY, "ai": "from ai_cli.main import cli\ncli()\n"}.items():
            (binaries / name).write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
            (binaries / name).chmod(0o700)
        self.log = root / "fake.log"
        self.record = root / "state" / "ai-cli-utils" / "sessions" / f"{SLOT}.agy.json"
        self.env = {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "AI_HOST": "test-host",
            "AI_CLI_SKIP_AUTO_UPDATE": "1",
            "AI_CLI_FAKE_LOG": str(self.log),
            "PATH": os.pathsep.join((str(binaries), os.environ["PATH"])),
            "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
        }
        self.command = str(binaries / "agy")

    def tmux(self, *args: str) -> str:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, check=True, timeout=30).stdout

    def start(self, *, fresh: bool) -> None:
        argv = [
            sys.executable,
            "-m",
            "ai_cli.agy_session",
            "launch",
            str(self.record),
            str(self.worktree),
            SLOT,
            NAME,
            "true" if fresh else "false",
            "local-tmux",
            "--command",
            self.command,
        ]
        env = ["env", "-u", "PYTEST_CURRENT_TEST", *(f"{key}={value}" for key, value in self.env.items())]
        launches = len(self.entries("open"))
        self.tmux(
            "new-session",
            "-d",
            "-s",
            SLOT,
            "-x",
            "100",
            "-y",
            "20",
            "-c",
            str(self.worktree),
            shlex.join([*env, *argv]) + " 2>&1; sleep 300",
        )
        self.wait(lambda: len(self.entries("open")) > launches, "the client to start")

    def stop(self) -> None:
        subprocess.run(["tmux", "kill-session", "-t", f"={SLOT}"], capture_output=True, check=False, timeout=30)

    def press(self, text: str, *, enter: bool = True) -> None:
        self.tmux("send-keys", "-t", f"={SLOT}:", "-l", text)
        if enter:
            self.tmux("send-keys", "-t", f"={SLOT}:", "Enter")

    def entries(self, key: str) -> list[dict]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if key in row]

    def resumed(self) -> str:
        argv = self.entries("argv")[-1]["argv"]
        return argv[argv.index("--conversation") + 1]

    def open_conversation(self) -> str:
        return self.entries("open")[-1]["open"]

    def renames(self) -> list[tuple[str, str]]:
        return [(r["conversation"], r["line"]) for r in self.entries("line") if "/rename" in r["line"]]

    def recorded(self) -> str | None:
        try:
            return json.loads(self.record.read_text(encoding="utf-8"))["conversation_id"]
        except (OSError, ValueError):
            return None

    def wait(self, condition, what: str) -> None:
        deadline = time.monotonic() + scaled(40)
        while not condition():
            if time.monotonic() > deadline:
                screen = self.tmux("capture-pane", "-p", "-t", f"={SLOT}:")
                pytest.fail(
                    f"timed out waiting for {what}\n{screen}\n{self.log.read_text() if self.log.exists() else ''}"
                )
            time.sleep(0.2)


@pytest.fixture
def session():
    if sys.platform != "linux":
        pytest.skip("OS exception: the fake client relies on the Linux live control bridge")
    runnable, reason = suite_conftest.tmux_runnable()
    if not runnable:
        pytest.skip(reason)
    base = suite_conftest.agy_scratch_base()
    if base is None:
        pytest.skip("The bridge test requires a directory outside volatile runtime paths")
    root = Path(__import__("tempfile").mkdtemp(prefix=suite_conftest.agy_scratch_prefix(), dir=base))
    suite_conftest.record_run_owner(root)
    fake = Session(root)
    try:
        yield fake
    finally:
        fake.stop()
        shutil.rmtree(root, ignore_errors=True)


def test_given_a_new_session_when_launched_then_its_conversation_is_named_once(session):
    session.start(fresh=True)
    first = session.open_conversation()
    session.wait(lambda: session.renames(), "the rename")
    time.sleep(scaled(8))

    assert session.renames() == [(first, f"/rename {NAME}")]


def test_given_a_new_conversation_inside_the_client_when_relaunched_then_it_is_named_and_reopened(session):
    session.start(fresh=True)
    session.wait(lambda: session.renames(), "the first rename")
    session.press("/new")
    session.wait(lambda: len(session.renames()) == 2, "the second rename")
    second = session.open_conversation()
    session.wait(lambda: session.recorded() == second, "the record to follow")
    session.stop()
    session.start(fresh=False)

    assert session.renames()[1] == (second, f"/rename {NAME}")
    assert session.resumed() == second


def test_given_a_switch_back_to_an_older_conversation_when_relaunched_then_that_one_is_reopened(session):
    session.start(fresh=True)
    first = session.open_conversation()
    session.wait(lambda: session.renames(), "the first rename")
    session.press("/new")
    session.wait(lambda: len(session.renames()) == 2, "the second rename")
    session.press(f"/resume {first}")
    session.wait(lambda: session.recorded() == first, "the record to follow back")
    session.stop()
    session.start(fresh=False)

    assert session.resumed() == first


def test_given_no_switch_when_relaunched_then_the_same_conversation_opens_untouched(session):
    session.start(fresh=True)
    first = session.open_conversation()
    session.wait(lambda: session.renames(), "the rename")
    session.stop()
    session.start(fresh=False)
    time.sleep(scaled(8))

    assert session.resumed() == first
    assert len(session.renames()) == 1


def test_given_a_new_conversation_with_nothing_saved_when_relaunched_then_the_saved_one_opens(session):
    session.start(fresh=True)
    first = session.open_conversation()
    session.wait(lambda: session.renames(), "the rename")
    session.press("/new empty")
    session.wait(lambda: len(session.renames()) == 2, "the second rename")
    empty = session.open_conversation()
    session.wait(lambda: session.recorded() == empty, "the record to follow")
    session.stop()
    session.start(fresh=False)

    assert session.resumed() == first


@pytest.mark.parametrize(("typed", "submit"), [("busy", True), ("half typed", False)])
def test_given_a_busy_or_half_typed_prompt_when_the_title_is_wrong_then_nothing_is_typed(session, typed, submit):
    session.start(fresh=True)
    first = session.open_conversation()
    session.wait(lambda: session.renames(), "the first rename")
    session.press(typed, enter=submit)
    time.sleep(0.5)
    (session.store / "annotations" / f"{first}.pbtxt").write_text('title:"Something else"\n', encoding="utf-8")
    time.sleep(scaled(8))
    screen = session.tmux("capture-pane", "-p", "-t", f"={SLOT}:")

    assert len(session.renames()) == 1
    assert "/rename" not in screen


def test_given_a_conversation_another_session_holds_when_opened_then_it_is_left_alone(session):
    session.start(fresh=True)
    first = session.open_conversation()
    session.wait(lambda: session.renames(), "the rename")
    other = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    session.record.with_name("g-other-1.agy.json").write_text(
        json.dumps({"slot": "g-other-1", "conversation_id": other}), encoding="utf-8"
    )
    session.press(f"/resume {other}")
    time.sleep(scaled(8))

    assert len(session.renames()) == 1
    assert session.recorded() == first


def test_given_a_launch_and_a_relaunch_when_started_then_both_pass_the_repository_project(session):
    projects = session.home / ".gemini" / "config" / "projects"
    session.start(fresh=True)
    session.wait(lambda: session.renames(), "the rename")
    session.stop()
    session.start(fresh=False)

    made = [json.loads(path.read_text(encoding="utf-8")) for path in projects.glob("*.json")]
    assert [project["name"] for project in made] == ["myrepo"]
    for launch in session.entries("argv"):
        assert launch["argv"][launch["argv"].index("--project") + 1] == made[0]["id"]


def test_given_a_project_that_cannot_be_created_when_launched_then_the_client_still_starts(session):
    config_dir = session.home / ".gemini" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "projects").write_text("not a directory", encoding="utf-8")

    session.start(fresh=True)

    assert "--project" not in session.entries("argv")[-1]["argv"]
