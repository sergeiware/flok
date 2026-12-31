"""A detached Codex session runs on the shared daemon with no terminal UI.

Design: docs/designs/codex-headless-sessions.md.

The real launch trampoline and the driver it execs run on a real pseudo-terminal against a fake
daemon that speaks the app-server protocol on a Unix socket and holds other sessions' threads.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import posix_shell
import pytest
from click.testing import CliRunner
from process_wait import process_wait_seconds

from ai_cli import codex_daemon, codex_headless
from ai_cli.session_script import get_engine_script

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the shared daemon and pseudo-terminals are POSIX-only")

OTHER = "66666666-7777-4888-8999-000000000000"
MINE = "11111111-2222-4333-8444-555555555555"
UNLOCKED = {"approvalPolicy": "never", "sandbox": {"type": "dangerFullAccess"}}
WAIT = process_wait_seconds()


class Daemon:
    """The shared daemon: records requests, holds threads and lets a test act as another client."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.path = home / "app-server-control" / "app-server-control.sock"
        self.path.parent.mkdir(parents=True)
        self.requests: list[tuple[str, dict]] = []
        self.loaded = [OTHER]
        self.policy = dict(UNLOCKED)
        self.resumed_as: str | None = None
        self.page = 100
        self.delay = 0.0
        self.clients: set = set()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.start()

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(WAIT)

    def start(self) -> None:
        async def begin():
            from websockets.asyncio.server import unix_serve

            self.server = await unix_serve(self._serve, str(self.path))

        self.run(begin())

    def stop(self) -> None:
        async def end():
            self.server.close()
            await self.server.wait_closed()

        self.run(end())
        self.path.unlink(missing_ok=True)

    def rollout(self, thread: str) -> Path:
        return self.home / "sessions" / "2026" / "01" / "01" / f"rollout-2026-01-01T00-00-00-{thread}.jsonl"

    def finish_turn(self, thread: str, cwd: Path) -> None:
        """Save the thread's rollout, as Codex does in its first turn, then report the turn's end."""
        rollout = self.rollout(thread)
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread, "cwd": str(cwd)}}) + "\n")
        self.notify("turn/completed", threadId=thread, turn={"id": "turn-1", "status": "completed"})

    def _answer(self, method: str, params: dict) -> dict:
        if method in {"thread/start", "thread/resume"}:
            thread = self.resumed_as or params.get("threadId") or MINE
            if thread not in self.loaded:
                self.loaded.append(thread)
            return {
                "thread": {"id": thread, "path": str(self.rollout(thread)), "name": None},
                "cwd": params["cwd"],
                "model": params.get("model", "default"),
                **self.policy,
            }
        if method == "thread/loaded/list":
            start = int(params.get("cursor") or 0)
            end = start + min(self.page, params["limit"])
            return {"data": self.loaded[start:end], "nextCursor": str(end) if end < len(self.loaded) else None}
        if method == "thread/read":
            return {"thread": {"id": params["threadId"], "path": str(self.rollout(params["threadId"]))}}
        if method == "turn/start":
            return {"turn": {"id": "turn-1"}}
        return {}

    async def _serve(self, client) -> None:
        self.clients.add(client)
        try:
            async for raw in client:
                frame = json.loads(raw)
                if "id" not in frame:
                    continue
                method, params = frame["method"], frame.get("params", {})
                if method.startswith("turn/"):
                    await asyncio.sleep(self.delay)
                await client.send(json.dumps({"id": frame["id"], "result": self._answer(method, params)}))
                self.requests.append((method, params))
        finally:
            self.clients.discard(client)

    def notify(self, method: str, **params) -> None:
        async def send():
            for client in list(self.clients):
                await client.send(json.dumps({"method": method, "params": params}))

        self.run(send())

    def sent(self, method: str) -> list[dict]:
        return [params for name, params in list(self.requests) if name == method]


def until(condition, what: str):
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if value := condition():
            return value
        time.sleep(0.02)
    raise AssertionError(f"never happened: {what}")


class Pane:
    """The session's launch command on a pseudo-terminal, read as a person sees it."""

    def __init__(
        self, root: Path, daemon: Daemon, *, first: bool = True, headless: bool = True, args=(), env=None
    ) -> None:
        import pty

        self.record = root / "state" / "slot.codex.json"
        self.record.parent.mkdir(exist_ok=True)
        self.cwd = root / "work"
        self.cwd.mkdir(exist_ok=True)
        programs = root / "bin"
        programs.mkdir(exist_ok=True)
        codex = programs / "codex"
        codex.write_text("#!/bin/sh\necho 'codex-cli 0.172.0'\n")
        codex.chmod(0o755)
        controller, terminal = pty.openpty()
        environment = {key: value for key, value in os.environ.items() if not key.startswith(("TMUX", "AI_CLI_"))}
        environment |= {
            "CODEX_HOME": str(daemon.home),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "HOME": str(root),
            "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "AI_SESSION_NAME": "myproject-1",
            **(env or {}),
        }
        self.process = subprocess.Popen(
            [
                *(sys.executable, "-m", "ai_cli.codex_session", "launch", str(self.record), str(self.cwd)),
                *("cx-myproject-1", str(first).lower(), "local-tmux"),
                *(["--headless"] if headless else []),
                "--",
                *args,
            ],
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            env=environment,
            cwd=self.cwd,
            start_new_session=True,
        )
        os.close(terminal)
        self.controller = controller
        self._text = ""

    @property
    def text(self) -> str:
        while select.select([self.controller], [], [], 0)[0]:
            try:
                data = os.read(self.controller, 65536)
            except OSError:
                break
            if not data:
                break
            self._text += data.decode("utf-8", "replace")
        return self._text

    def shows(self, wanted: str) -> None:
        try:
            until(lambda: wanted in self.text, wanted)
        except AssertionError as exc:
            raise AssertionError(f"the pane never showed {wanted!r}:\n{self.text}") from exc

    def type(self, text: str) -> None:
        os.write(self.controller, text.encode())

    def slot(self) -> dict:
        return json.loads(self.record.read_text())

    def ends(self) -> int:
        def ended():
            _ = self.text
            return self.process.poll() is not None

        until(ended, "the session ended")
        return self.process.returncode

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        os.close(self.controller)


@pytest.fixture
def root():
    path = Path(tempfile.mkdtemp(prefix="cxh-", dir="/tmp" if sys.platform != "win32" else None))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def daemon(root):
    running = Daemon(root / "codex")
    yield running
    running.stop()


@pytest.fixture
def pane(root, daemon):
    opened: list[Pane] = []

    def launch(**options) -> Pane:
        opened.append(Pane(root, daemon, **options))
        return opened[-1]

    yield launch
    for each in opened:
        each.close()


@posix_only
def test_new_session_starts_a_named_thread_with_its_policy_and_confirms_the_exact_id(daemon, pane):
    session = pane(
        args=("-m", "some-model", "-c", 'model_reasoning_effort="low"'), env={"AI_X_" + "TOK" + "EN": "hid" + "den"}
    )
    session.shows("runs in the shared daemon")

    (started,) = daemon.sent("thread/start")
    assert started["cwd"] == str(session.cwd.resolve())
    assert (started["sandbox"], started["approvalPolicy"]) == ("danger-full-access", "never")
    assert started["model"] == "some-model"
    assert started["config"]["model_reasoning_effort"] == "low"
    variables = started["config"]["shell_environment_policy.set"]
    assert variables["AI_SESSION_NAME"] == "myproject-1"
    assert "hidden" not in json.dumps(started)
    assert not [name for name in variables if "TOKEN" in name]
    assert daemon.sent("thread/name/set") == [{"threadId": MINE, "name": "myproject-1"}]
    assert daemon.sent("thread/loaded/list"), "the shared daemon must list the thread before confirmation"
    slot = session.slot()
    assert (slot["phase"], slot["thread_id"], slot["result"]) == ("confirmed", MINE, "live-only")
    assert slot["in_flight"]["writer"]["pid"] == session.process.pid


@posix_only
def test_first_finished_turn_makes_the_thread_resumable_by_the_next_launch(daemon, pane):
    first = pane()
    first.shows("runs in the shared daemon")
    daemon.finish_turn(MINE, first.cwd)
    until(lambda: first.slot()["result"] == "confirmed", "the slot kept the rollout")
    first.type("/quit\n")
    assert first.ends() == 0

    second = pane(first=False)
    second.shows("runs in the shared daemon")
    assert [params["threadId"] for params in daemon.sent("thread/resume")] == [MINE]
    assert len(daemon.sent("thread/start")) == 1


@posix_only
def test_attended_supervisor_relaunches_a_migrated_session_detached(daemon, pane, root):
    first = pane()
    first.shows("runs in the shared daemon")
    daemon.finish_turn(MINE, first.cwd)
    until(lambda: first.slot()["result"] == "confirmed", "the slot kept the rollout")
    first.type("/quit\n")
    assert first.ends() == 0

    state = root / "state" / "ai-cli-utils"
    state.mkdir(parents=True, exist_ok=True)
    (state / "iterm2-sessions.json").write_text(
        json.dumps(
            {
                "schema": 2,
                "sessions": [
                    {
                        "kind": "local",
                        "name": "cx-myproject-1",
                        "generation": "generation",
                        "run_state": "running",
                        "boot_recipe": {"engine": "cx", "options": {"codex_headless": True}},
                    }
                ],
            }
        )
    )
    prompt = state / "gg-resume-prompt-cx-myproject-1.codex"
    prompt.write_text("continue the work")
    second = pane(first=False, headless=False, env={"AI_CLI_RUN_GENERATION": "generation"})
    second.shows("runs in the shared daemon")
    assert [params["threadId"] for params in daemon.sent("thread/resume")] == [MINE]
    sent = until(lambda: daemon.sent("turn/start"), "the preserved resume prompt")
    assert sent[0]["input"][0]["text"] == "continue the work"
    assert not prompt.exists()


@posix_only
def test_migrated_relaunch_refuses_when_its_slot_is_missing(daemon, pane, root):
    state = root / "state" / "ai-cli-utils"
    state.mkdir(parents=True, exist_ok=True)
    (state / "iterm2-sessions.json").write_text(
        json.dumps(
            {
                "schema": 2,
                "sessions": [
                    {
                        "kind": "local",
                        "name": "cx-myproject-1",
                        "generation": "generation",
                        "run_state": "running",
                        "boot_recipe": {"engine": "cx", "options": {"codex_headless": True}},
                    }
                ],
            }
        )
    )
    second = pane(first=False, headless=False, env={"AI_CLI_RUN_GENERATION": "generation"})
    assert second.ends() != 0
    assert not daemon.sent("thread/start")
    assert not daemon.sent("thread/resume")


@posix_only
def test_typed_lines_are_prompts_and_a_pasted_block_is_one_prompt(daemon, pane):
    session = pane()

    def submitted() -> list[dict]:
        return daemon.sent("turn/start") + daemon.sent("turn/steer")

    session.shows("runs in the shared daemon")
    session.type("fix the tesy\x7ft\n")
    until(lambda: len(submitted()) == 1, "the first prompt")
    session.type("line one\nline two\n")
    until(lambda: len(submitted()) == 2, "the pasted prompt")
    session.type("\x1b[200~held\n\x1b[201~")
    session.type("\n")
    until(lambda: len(submitted()) == 3, "the bracketed paste")

    prompts = [params["input"][0]["text"] for params in submitted()]
    assert prompts == ["fix the test", "line one\nline two", "held"]
    assert {params["threadId"] for params in submitted()} == {MINE}


@posix_only
def test_a_prompt_during_a_turn_steers_it_and_ctrl_c_interrupts_it(daemon, pane):
    session = pane()
    session.shows("runs in the shared daemon")
    daemon.notify("turn/started", threadId=OTHER, turn={"id": "theirs"})
    daemon.notify("turn/started", threadId=MINE, turn={"id": "turn-9"})
    daemon.notify("warning", threadId=MINE, message="turn is on")
    session.shows("turn is on")
    session.type("also this\n")
    (steered,) = until(lambda: daemon.sent("turn/steer"), "the steer")
    assert (steered["expectedTurnId"], steered["input"][0]["text"]) == ("turn-9", "also this")
    os.kill(session.process.pid, signal.SIGINT)
    until(lambda: daemon.sent("turn/interrupt") == [{"threadId": MINE, "turnId": "turn-9"}], "the interrupt")


@posix_only
def test_pane_shows_only_this_thread_without_terminal_escapes(daemon, pane):
    session = pane()
    session.shows("runs in the shared daemon")
    daemon.notify("item/completed", threadId=OTHER, item={"type": "agentMessage", "text": "someone else"})
    daemon.notify("item/completed", threadId=MINE, item={"type": "agentMessage", "text": "mine \x1b]0;x\x07done"})
    session.shows("done")
    assert "someone else" not in session.text
    assert "\x1b]0" not in session.text


@posix_only
def test_resume_prompt_file_is_the_first_prompt(root, daemon, pane):
    prompt = root / "prompt.txt"
    prompt.write_text("carry on\n")
    pane(env={"AI_CLI_CODEX_PROMPT_FILE": str(prompt)})
    (started,) = until(lambda: daemon.sent("turn/start"), "the resume prompt")
    assert started["input"][0]["text"] == "carry on\n"
    assert not prompt.exists()


@posix_only
@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        ("policy", {**UNLOCKED, "approvalPolicy": "on-request"}, "approval policy is on-request"),
        ("policy", {**UNLOCKED, "sandbox": {"type": "readOnly"}}, "sandbox is readOnly"),
    ],
)
def test_policy_the_daemon_did_not_apply_stops_the_session_before_any_turn(daemon, pane, setting, value, message):
    setattr(daemon, setting, value)
    session = pane(args=("do it",))
    session.shows(message)
    assert session.ends() == 1
    assert not daemon.sent("turn/start")


@posix_only
def test_daemon_opening_another_thread_stops_the_session(daemon, pane):
    first = pane()
    first.shows("runs in the shared daemon")
    daemon.finish_turn(MINE, first.cwd)
    until(lambda: first.slot()["result"] == "confirmed", "the slot kept the rollout")
    first.type("/quit\n")
    first.ends()
    daemon.resumed_as = OTHER
    second = pane(first=False)
    second.shows("opened another thread")
    assert second.ends() == 1


@posix_only
def test_lost_daemon_is_reopened_on_the_same_thread_and_waiting_prompts_are_sent(daemon, pane):
    session = pane()
    session.shows("runs in the shared daemon")
    daemon.stop()
    session.shows("Connecting again")
    session.type("while away\n")
    daemon.start()
    until(lambda: daemon.sent("turn/start"), "the waiting prompt")
    assert [params["threadId"] for params in daemon.sent("thread/resume")] == [MINE]
    assert daemon.sent("turn/start")[0]["input"][0]["text"] == "while away"


@posix_only
def test_terminate_stops_the_session_and_leaves_the_daemon_and_its_threads(daemon, pane):
    session = pane()
    session.shows("runs in the shared daemon")
    os.kill(session.process.pid, signal.SIGTERM)
    assert session.ends() == 128 + signal.SIGTERM
    assert daemon.loaded == [OTHER, MINE]
    assert not [name for name, _ in daemon.requests if name in {"thread/archive", "thread/delete"}]


@posix_only
@pytest.mark.parametrize("page", [1, 100])
def test_publisher_view_shows_and_accepts_only_the_confirmed_thread(root, daemon, page):
    from ai_cli import codex_daemon, codex_thread_view

    daemon.page = page
    confirmed: list[str | None] = [None]
    listen = root / "view.sock"

    async def scenario():
        serving = asyncio.create_task(codex_thread_view.serve(listen, daemon.path, lambda: confirmed[0]))
        while not listen.exists():
            await asyncio.sleep(0.01)
        client = await codex_daemon.Client.open(listen)
        try:
            assert (await client.call("thread/loaded/list", {"limit": 2})) == {"data": [], "nextCursor": None}
            daemon.loaded.append(MINE)
            confirmed[0] = MINE
            assert (await client.call("thread/loaded/list", {"limit": 2})) == {"data": [MINE], "nextCursor": None}
            assert (await client.call("thread/read", {"threadId": MINE}))["thread"]["id"] == MINE
            for method, params in (
                ("thread/read", {"threadId": OTHER}),
                ("thread/start", {"threadId": MINE}),
                ("thread/list", {"threadId": MINE}),
            ):
                with pytest.raises(codex_daemon.Refused, match="only its own session"):
                    await client.call(method, params)
            await asyncio.to_thread(daemon.notify, "turn/completed", threadId=OTHER, turn={"id": "theirs"})
            await asyncio.to_thread(daemon.notify, "turn/completed", threadId=MINE, turn={"id": "ours"})
            async with asyncio.timeout(WAIT):
                assert (await client.events.get())["params"]["turn"]["id"] == "ours"
        finally:
            await client.close()
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)

    asyncio.run(scenario())
    assert (listen.stat().st_mode & 0o777) == 0o600
    assert not [params for method, params in daemon.requests if method == "thread/start"]


@posix_only
def test_check_accepts_a_reachable_daemon_and_names_what_only_the_terminal_ui_takes(daemon, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(daemon.home))
    monkeypatch.setattr(codex_headless._config, "load_config", lambda **_: {})
    assert codex_headless.check(["-m", "some-model", "a prompt"]) == 0
    assert codex_headless.check(["--search"]) == 1
    assert "--search" in "".join(capsys.readouterr())
    monkeypatch.setattr(codex_headless._config, "load_config", lambda **_: {"codex": {"headless": {"enabled": False}}})
    assert codex_headless.check([]) == 1
    monkeypatch.setenv("CODEX_HOME", str(daemon.home / "none"))
    monkeypatch.setattr(codex_headless._config, "load_config", lambda **_: {})
    assert codex_headless.check([]) == 1
    assert "does not exist" in "".join(capsys.readouterr())


def _script(**options) -> str:
    return get_engine_script("cx", "myproject-1", "cx-myproject-1", "cx-", "myproject", **options)


def test_unlisted_shared_thread_is_not_confirmed(monkeypatch, tmp_path):
    class Client:
        async def call(self, method, _params):
            if method == "thread/resume":
                return {"thread": {"id": MINE, "path": None, "name": "session"}, "cwd": str(tmp_path), **UNLOCKED}
            if method == "thread/loaded/list":
                return {"data": [], "nextCursor": None}
            raise AssertionError(method)

    async def open_client(_path):
        return Client()

    monkeypatch.setattr(codex_headless.Client, "open", open_client)
    monkeypatch.setattr(codex_headless, "publish_thread", lambda *_: pytest.fail("unlisted thread published"))
    session = codex_headless.Session(codex_headless.Options(), MINE, "session", str(tmp_path), tmp_path / "socket")
    with pytest.raises(codex_headless.Fatal, match="did not list"):
        asyncio.run(session.open())


@pytest.mark.parametrize(
    "pages",
    [
        [{"data": [MINE, None], "nextCursor": None}],
        [{"data": [MINE], "nextCursor": "a"}, {"data": [], "nextCursor": "b"}, {"data": [], "nextCursor": "a"}],
    ],
)
def test_incomplete_shared_thread_census_is_refused(pages):
    class Client:
        async def call(self, _method, _params):
            return pages.pop(0)

    with pytest.raises(codex_daemon.Refused):
        asyncio.run(codex_daemon.loaded_threads(Client()))


@posix_only
def test_failed_open_does_not_remove_another_drivers_thread_file(monkeypatch, tmp_path):
    existing = tmp_path / "thread.env"
    existing.write_text("existing owner", encoding="utf-8")
    monkeypatch.setattr(codex_headless, "thread_file", lambda _thread: existing)
    session = codex_headless.Session(codex_headless.Options(), MINE, "session", str(tmp_path), tmp_path / "socket")

    async def fail(_prompt):
        raise codex_headless.Fatal("thread not proved")

    monkeypatch.setattr(session, "run", fail)
    with pytest.raises(codex_headless.Fatal, match="thread not proved"):
        asyncio.run(codex_headless.drive(session, None))
    assert existing.read_text(encoding="utf-8") == "existing owner"


def test_pinned_initial_daemon_loss_exits_to_the_fallback_path(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_CLI_CODEX_PINNED_FALLBACK", "pending")
    session = codex_headless.Session(codex_headless.Options(), MINE, "session", str(tmp_path), tmp_path / "socket")

    async def lost():
        raise codex_daemon.DaemonLost("connection ended")

    monkeypatch.setattr(session, "open", lost)
    with pytest.raises(codex_headless.Fatal, match="could not confirm"):
        asyncio.run(session.run(None))


@posix_only
def test_headless_input_proof_refuses_kernel_bytes_and_buffered_draft(tmp_path):
    import select
    import tty

    master, slave = os.openpty()
    try:
        tty.setcbreak(slave)
        session = codex_headless.Session(codex_headless.Options(), MINE, "session", str(tmp_path), tmp_path / "socket")
        session._opened = True
        session.client = object()
        lines = codex_headless.Lines(lambda _: None)
        arrived = asyncio.Queue()
        assert codex_headless.pane_input_empty(slave, lines, arrived, session)
        os.write(master, b"draft")
        assert select.select([slave], [], [], 5)[0] == [slave]
        assert not codex_headless.pane_input_empty(slave, lines, arrived, session)
        lines.feed(os.read(slave, 5))
        assert not codex_headless.pane_input_empty(slave, lines, arrived, session)
        lines.take()
        assert codex_headless.pane_input_empty(slave, lines, arrived, session)
        arrived.put_nowait(b"queued")
        assert not codex_headless.pane_input_empty(slave, lines, arrived, session)
    finally:
        os.close(master)
        os.close(slave)


def test_old_supervisor_namer_leaves_detached_prompt_for_the_driver(tmp_path, monkeypatch):
    from ai_cli import codex_session, session_run_state

    prompt = tmp_path / "prompt"
    prompt.write_text("resume this work")
    monkeypatch.setenv("AI_CLI_RUN_GENERATION", "generation")
    monkeypatch.setattr(session_run_state, "codex_relaunch_headless", lambda *_: True)
    monkeypatch.setattr(codex_session, "_ready", lambda *_: pytest.fail("namer touched a detached pane"))
    reason = codex_session.name_session("session", tmux_target="cx-session", prompt_file=prompt)
    assert reason == "the detached session names its own thread"
    assert prompt.read_text() == "resume this work"


def test_namer_refuses_if_session_becomes_detached_before_typing(tmp_path, monkeypatch):
    from ai_cli import codex_session, session_run_state

    prompt = tmp_path / "prompt"
    prompt.write_text("resume this work")
    monkeypatch.setenv("AI_CLI_RUN_GENERATION", "generation")
    modes = iter([False, True])
    monkeypatch.setattr(session_run_state, "codex_relaunch_headless", lambda *_: next(modes))
    monkeypatch.setattr(codex_session, "_ready", lambda *_: True)
    monkeypatch.setattr(codex_session, "_type_tmux", lambda *_: pytest.fail("namer typed into a detached pane"))
    reason = codex_session.name_session("session", tmux_target="cx-session", prompt_file=prompt, home=tmp_path)
    assert reason == "the detached session names its own thread"
    assert prompt.read_text() == "resume this work"


@pytest.mark.parametrize("failure", ["none", "first-proof", "second-proof", "version"])
def test_failed_detached_open_falls_back_only_after_two_proofs(monkeypatch, tmp_path, failure):
    import psutil

    from ai_cli import codex_session, session_restart
    from ai_cli.session_launch import terminal

    class Handoff(BaseException):
        pass

    plan = {
        "session": "cx-example",
        "thread": MINE,
        "version": "2.3.4",
        "config": "hooks=1",
        "publisher": "",
        "server_config": [],
        "permissions": ["--sandbox", "workspace-write"],
        "workspace": [],
        "model_flags": [],
        "extra": [],
        "tui_extra": [],
    }
    monkeypatch.setenv(codex_session.FALLBACK_ENV, json.dumps(plan))
    monkeypatch.setattr(psutil, "Process", lambda _: SimpleNamespace(create_time=lambda: 9.0))
    checks = []

    class Client:
        async def close(self):
            pass

    async def open_client(_path):
        return Client()

    async def proved(*_args):
        checks.append(True)
        return not (failure == "first-proof" or (failure == "second-proof" and len(checks) == 2))

    monkeypatch.setattr(codex_headless.Client, "open", open_client)
    monkeypatch.setattr(session_restart, "codex_terminal_fallback_proved", proved)
    monkeypatch.setattr(session_restart, "codex_pinned_launch_mode", lambda *_: True)
    monkeypatch.setattr(codex_session, "_publisher_attach", lambda *_: None)
    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout="codex-cli 9.0\n" if failure == "version" else "codex-cli 2.3.4\n"
        ),
    )
    calls = []

    def handoff(_program, argv):
        calls.append(argv)
        raise Handoff

    monkeypatch.setattr(terminal, "_exec_handoff", handoff)
    session = codex_headless.Session(codex_headless.Options(), MINE, "session", str(tmp_path), tmp_path / "socket")
    if failure == "none":
        with pytest.raises(Handoff):
            asyncio.run(codex_headless.terminal_fallback(session))
        assert calls[0][-3:] == ["resume", "--no-daemon", MINE]
    else:
        assert asyncio.run(codex_headless.terminal_fallback(session)) is False
        assert calls == []


def test_only_a_headless_script_asks_for_the_daemon_and_its_metadata_says_so():
    attended = _script(codex_args=["-m", "some-model"])
    headless = _script(codex_args=["-m", "some-model"], codex_headless=True)
    assert "codex-headless-check" not in attended and "--headless" not in attended and "_cx_headless" not in attended
    assert "ai internal codex-headless-check -m some-model;" in headless
    assert re.search(r'codex_session launch .*local-tmux "\$\{_cx_headless\[@\]\}" -- -m some-model', headless)
    assert '"codex_headless": true' in headless
    if shell := posix_shell.bash():
        subprocess.run([shell, "-n"], input=headless, encoding="utf-8", check=True)


def test_terminal_ui_reason_needs_a_detached_launch():
    from ai_cli.main import _cli_group

    result = CliRunner().invoke(_cli_group, ["cx", "session-1", "--tui", "needs the picker"])
    assert result.exit_code == 2
    assert "--detached" in result.output


@pytest.mark.parametrize("shell", ["bash", "zsh"])
@pytest.mark.parametrize(("mode", "words"), [("", 0), ("--headless", 1)])
def test_given_the_check_refused_when_the_script_launches_then_no_empty_argument_is_passed(shell, mode, words):
    program = posix_shell.require_bash() if shell == "bash" else shutil.which(shell)
    if program is None:
        pytest.skip(f"{shell} is not installed")
    token = re.search(r"local-tmux (\S*_cx_headless\S*)", _script(codex_headless=True))
    done = subprocess.run(
        [program, "-c", f"_cx_headless=({mode}); set -- {token[1]}; echo $#"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert int(done.stdout) == words


@pytest.mark.parametrize(
    ("detached", "reason", "running", "recipe", "expected"),
    [
        (True, "", None, None, True),
        (True, "needs the picker", None, None, False),
        (False, "", None, None, False),
        (True, "", None, {}, False),
        (True, "", None, {"codex_headless": True}, True),
        (False, "", True, None, True),
        (False, "", False, None, False),
    ],
)
def test_a_new_launch_decides_and_a_running_or_replayed_session_keeps_its_mode(
    tmp_path, detached, reason, running, recipe, expected
):
    from ai_cli.session_launch.detached import codex_headless as decide

    script = None
    if running is not None:
        script = tmp_path / "session.sh"
        script.write_text(_script(codex_headless=running), encoding="utf-8")
    chosen = decide(
        detached=detached,
        running=script,
        replay_recipe=None if recipe is None else {"options": recipe},
        tui_reason=reason,
    )
    assert chosen is expected


def test_variables_that_may_hold_a_secret_or_guard_the_launch_stay_out_of_the_thread():
    kept = {"AI_SESSION_NAME": "myproject-1", "PATH": "/bin", "AI_PATTERN": "x", "BEADS_DIR": "/b"}
    dropped = {
        "AI_DB_PASS": "x",
        "AI_PAT": "x",
        "AI_JWT": "x",
        "AI_CLI_RUN_GENERATION": "x",
        "BEADS_DATABASE_URL": "mysql://{}:{}@host/db".format("user", "word"),
        "HOME": "/srv/user",
    }
    assert codex_headless.shell_environment(kept | dropped) == kept


@pytest.mark.parametrize(
    ("applied", "problem"),
    [
        ({"writableRoots": ["/work", "/data"], "excludeSlashTmp": True}, None),
        ({"writableRoots": ["/data", "/etc"], "excludeSlashTmp": True}, "/etc"),
        ({"writableRoots": ["/data"]}, "exclude_slash_tmp"),
    ],
)
def test_a_workspace_sandbox_wider_than_asked_is_refused(applied, problem):
    options = codex_headless.parse_options(
        [
            *("--sandbox", "workspace-write", "-c", 'sandbox_workspace_write.writable_roots=["/data"]'),
            *("-c", "sandbox_workspace_write.exclude_slash_tmp=true"),
        ]
    )
    answer = {"thread": {"id": MINE}, "cwd": "/work", "sandbox": {"type": "workspaceWrite", **applied}}
    if problem is None:
        assert codex_headless.prove(answer, options, "/work", MINE)["id"] == MINE
    else:
        with pytest.raises(codex_headless.Fatal, match=problem):
            codex_headless.prove(answer, options, "/work", MINE)


@posix_only
def test_prompts_typed_while_one_is_being_sent_are_each_sent_once_and_join_its_turn(daemon, pane):
    session = pane(args=("first",))
    daemon.delay = 0.6
    session.shows("runs in the shared daemon")
    session.type("second\n")
    time.sleep(0.3)
    session.type("third\n")
    until(lambda: len(daemon.sent("turn/steer")) == 2, "both later prompts")
    texts = [params["input"][0]["text"] for name in ("turn/start", "turn/steer") for params in daemon.sent(name)]
    assert texts == ["first", "second", "third"]


@posix_only
def test_hooks_can_find_the_session_of_a_thread_while_its_driver_runs(root, daemon, pane):
    session = pane(env={"AI_SESSION_NAME": "myproject-1", "AI_ACCESS_TOKEN": "x"})
    session.shows("runs in the shared daemon")
    record = next((root / "state").rglob("codex-threads/*.env"))
    lines = record.read_text().splitlines()
    assert record.stem == daemon.sent("thread/name/set")[0]["threadId"]
    assert "AI_SESSION_NAME=myproject-1" in lines
    assert f"AI_CODEX_DRIVER_PID={session.process.pid}" in lines
    assert not any("TOKEN" in line for line in lines)
    session.type("/quit\n")
    until(lambda: not record.exists(), "the record to go")


def test_publisher_view_refuses_repeated_and_malformed_cursors():
    from ai_cli import codex_thread_view

    async def scenario(pages):
        sent, returned = [], []

        async def to_daemon(frame):
            sent.append(frame)

        async def to_client(frame):
            returned.append(frame)

        gate = codex_thread_view.Gate(lambda: MINE, to_client=to_client, to_daemon=to_daemon)
        await gate.from_client({"id": 42, "method": "thread/loaded/list"})
        for cursor in pages:
            assert sent
            request = sent.pop(0)
            await gate.from_daemon({"id": request["id"], "result": {"data": [OTHER], "nextCursor": cursor}})
        assert returned and "error" in returned[-1]
        assert not sent

    asyncio.run(scenario(["a", "b", "a"]))
    asyncio.run(scenario([12]))


@pytest.mark.parametrize("status", ["disabled", "connecting", "errored", "unknown", None])
def test_remote_control_proof_refuses_every_nonconnected_state(status):
    class Client:
        async def call(self, method, params):
            assert method == "remoteControl/status/read"
            assert params is None
            return {"status": status}

    assert asyncio.run(codex_daemon.remote_control_connected(Client())) is False


def test_remote_control_proof_accepts_connected_state():
    class Client:
        async def call(self, method, params):
            assert method == "remoteControl/status/read"
            assert params is None
            return {"status": "connected"}

    assert asyncio.run(codex_daemon.remote_control_connected(Client())) is True


@pytest.mark.parametrize("fault", [None, "loaded", "pid", "pidtype", "birth", "changed", "malformed"])
def test_proof_of_thread_absence_is_scoped_to_the_same_daemon(monkeypatch, fault):
    from types import SimpleNamespace

    class Client:
        def __init__(self):
            self.reads = 0

        async def call(self, method, _params):
            if method == "server/diagnostics":
                self.reads += 1
                pid = 101 if fault == "pid" or (fault == "changed" and self.reads == 2) else 100
                return {"process": {"id": float(pid) if fault == "pidtype" else pid}}
            assert method == "thread/loaded/list"
            return {
                "data": [MINE] if fault == "loaded" else ([1] if fault == "malformed" else [OTHER]),
                "nextCursor": None,
            }

    from ai_cli import codex_daemon

    monkeypatch.setattr(
        codex_daemon.psutil,
        "Process",
        lambda _: SimpleNamespace(create_time=lambda: 11.0 if fault == "birth" else 10.0),
    )
    result = asyncio.run(codex_daemon.thread_absent_from_daemon(Client(), MINE, 100, 10.0))
    assert result is (fault is None)
