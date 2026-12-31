"""Run a detached Codex session with no terminal UI, on the host's shared daemon.

The terminal UI keeps its thread in a process of its own, so other clients of the account see
the thread as open elsewhere. Here the thread runs in the shared daemon, where every client can
read and prompt it, and this process takes the terminal UI's place in the session: the launch
trampoline execs it, so it is the slot's recorded writer. It opens the slot's thread, proves the
policy the daemon applied, confirms the slot, turns lines typed into the pane into prompts and
shows the thread's messages.

Design: docs/designs/codex-headless-sessions.md.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import re
import signal
import sys
import tomllib
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import codex_daemon, output
from . import config as _config
from .atomic_file import replace_file, write_private
from .codex_daemon import Client, DaemonLost, Refused
from .codex_session import HEADLESS_FLAG, _take_prompt, write_pane_binding
from .launch_permissions import SESSION_NAME_ENV
from .output import Tag, Untagged

RECONNECT_SECONDS = (1, 2, 5, 10, 30)
SETTLE_SECONDS = 0.15
"""How long input must be quiet after a line end before the line is a prompt, so a pasted block stays one prompt."""
SANDBOX_POLICIES = {
    "danger-full-access": "dangerFullAccess",
    "workspace-write": "workspaceWrite",
    "read-only": "readOnly",
}
_VALUE_OPTIONS = {
    "-m": "model",
    "--model": "model",
    "-c": "config",
    "--config": "config",
    "-s": "sandbox",
    "--sandbox": "sandbox",
    "-a": "approval",
    "--ask-for-approval": "approval",
}
_SHELL_SET = "shell_environment_policy.set"
_SHELL_VARIABLES = re.compile(
    r"(AI|BEADS)_[A-Z0-9_]+|BASH_ENV|CLAUDE_CODE_TASK_LIST_ID|AGENT_WAKE_SESSION|VIRTUAL_ENV|TMUX|TMUX_PANE|PATH"
)
_SECRET_NAMES = re.compile(r"KEY|TOKEN|SECRET|PASS|CRED|AUTH|JWT|COOKIE|BEARER|PRIVATE|DSN|_PAT(?:_|$)|^AI_CLI_")
"""Names that suggest a secret, and the launcher's own variables, some of which guard a session's exit."""
_SECRET_VALUES = re.compile(r"://[^/\s@]*:[^/\s@]*@")
_COMMAND = re.compile(r"/([a-z][a-z-]*)(?:\s+(.*))?", re.DOTALL)
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|O.|.)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BRACKETED_PASTE = ("\x1b[200~", "\x1b[201~", "\x1b[?2004h", "\x1b[?2004l")
_PASTE_ON, _PASTE_OFF, _PASTE_ENABLE, _PASTE_DISABLE = _BRACKETED_PASTE
_CONFIRM_SECONDS = 60


class Unsupported(ValueError):
    """An option only the terminal UI understands."""


class Fatal(RuntimeError):
    """The session cannot run as asked."""


@dataclass
class Options:
    model: str | None = None
    sandbox: str | None = None
    approval: str | None = None
    config: dict = field(default_factory=dict)
    prompt: str | None = None


def _config_value(text: str) -> tuple[str, object]:
    key, separator, raw = text.partition("=")
    if not separator or not key.strip():
        raise Unsupported(f"-c {text}")
    try:
        value = tomllib.loads(f"value = {raw}")["value"]
    except tomllib.TOMLDecodeError:
        value = raw.strip()
    return key.strip(), value


def parse_options(args: Sequence[str]) -> Options:
    """The Codex command-line options a headless session can carry; any other raises ``Unsupported``."""
    options = Options()
    pending = deque(args)
    positional: list[str] = []
    while pending:
        arg = pending.popleft()
        if arg == "--":
            positional.extend(pending)
            break
        if arg == "--dangerously-bypass-approvals-and-sandbox":
            options.sandbox, options.approval = "danger-full-access", "never"
            continue
        name, separator, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        kind = _VALUE_OPTIONS.get(name)
        if kind is None:
            if arg.startswith("-"):
                raise Unsupported(arg)
            positional.append(arg)
            continue
        if not separator:
            if not pending:
                raise Unsupported(arg)
            value = pending.popleft()
        if kind == "config":
            key, parsed = _config_value(value)
            options.config[key] = parsed
        else:
            setattr(options, kind, value)
    if len(positional) > 1:
        raise Unsupported(" ".join(positional))
    options.prompt = positional[0] if positional else None
    for key, attribute in (("sandbox_mode", "sandbox"), ("approval_policy", "approval")):
        value = options.config.pop(key, None)
        if getattr(options, attribute) is None and value is not None:
            if not isinstance(value, str):
                raise Unsupported(f"-c {key}")
            setattr(options, attribute, value)
    if options.sandbox is not None and options.sandbox not in SANDBOX_POLICIES:
        raise Unsupported(f"--sandbox {options.sandbox}")
    return options


def refusal(args: Sequence[str]) -> str | None:
    """Why this launch cannot run without the terminal UI, else ``None``."""
    if sys.platform == "win32":
        return "the shared Codex daemon is reached over a Unix socket"
    if not _config.read_codex_headless_enabled(_config.load_config(read_only=True)):
        return "[codex.headless] enabled is false"
    try:
        parse_options(args)
    except Unsupported as exc:
        return f"only the terminal UI takes {exc}"
    return codex_daemon.unreachable()


def check(args: Sequence[str]) -> int:
    """``ai internal codex-headless-check``: 0 when a detached launch may run headless."""
    try:
        reason = refusal(args)
    except ValueError as exc:
        reason = str(exc)
    if reason is None:
        return 0
    output.warning(
        Tag.SESSION, "session", f"Starting Codex with its terminal UI, so other clients cannot prompt it: {reason}"
    )
    return 1


def shell_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """This session's variables for the commands its thread runs.

    The daemon serves every session, so commands inherit the daemon's environment. The thread's
    configuration is stored and shown by clients, so a variable that may hold a secret stays out.
    """
    return {
        name: value
        for name, value in environ.items()
        if _SHELL_VARIABLES.fullmatch(name) and not _SECRET_NAMES.search(name) and not _SECRET_VALUES.search(value)
    }


def thread_file(thread: str) -> Path:
    return _config.get_xdg_state_home() / "codex-threads" / f"{thread}.env"


def publish_thread(thread: str, environ: Mapping[str, str]) -> None:
    """Say which session a thread belongs to, one ``NAME=value`` per line.

    Codex runs a thread's hooks as children of the daemon, with the daemon's environment, so the
    thread id in a hook's input is all that names the session. ``AI_CODEX_DRIVER_PID`` is this
    process: a file whose driver is gone is stale.
    """
    values = {**shell_environment(environ), "AI_CODEX_DRIVER_PID": str(os.getpid())}
    text = "".join(f"{name}={value}\n" for name, value in sorted(values.items()) if "\n" not in value)
    target = thread_file(thread)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = target.with_suffix(f".{os.getpid()}.tmp")
    write_private(staging, text.encode())
    replace_file(staging, target)


def thread_params(options: Options, environ: Mapping[str, str], cwd: str) -> dict:
    config = dict(options.config)
    variables = shell_environment(environ)
    explicit = config.pop(_SHELL_SET, {})
    if isinstance(explicit, dict):
        variables |= explicit
    for key in [key for key in config if key.startswith(f"{_SHELL_SET}.")]:
        variables[key.removeprefix(f"{_SHELL_SET}.")] = config.pop(key)
    config[_SHELL_SET] = variables
    params = {"cwd": cwd, "config": config}
    if options.model:
        params["model"] = options.model
    if options.approval:
        params["approvalPolicy"] = options.approval
    if options.sandbox:
        params["sandbox"] = options.sandbox
    return params


def prove(result: Mapping, options: Options, cwd: str, target: str | None) -> dict:
    """The opened thread, once the daemon's answer shows the thread, directory and policy asked for."""
    thread = result.get("thread")
    if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
        raise Fatal("the Codex daemon named no thread")
    if target is not None and thread["id"] != target:
        raise Fatal("the Codex daemon opened another thread than this session's")
    applied = result.get("cwd")
    if not isinstance(applied, str) or Path(applied).resolve() != Path(cwd).resolve():
        raise Fatal(f"the thread's directory is {applied}, not {cwd}")
    sandbox = result.get("sandbox")
    kind = sandbox.get("type") if isinstance(sandbox, dict) else None
    if options.sandbox is not None and kind != SANDBOX_POLICIES[options.sandbox]:
        raise Fatal(f"the thread's sandbox is {kind}, not {options.sandbox}")
    if options.approval is not None and result.get("approvalPolicy") != options.approval:
        raise Fatal(f"the thread's approval policy is {result.get('approvalPolicy')}, not {options.approval}")
    if isinstance(sandbox, dict) and kind == "workspaceWrite":
        _prove_workspace(sandbox, options.config, cwd)
    return thread


def _prove_workspace(sandbox: Mapping, config: Mapping, cwd: str) -> None:
    """Refuse a workspace sandbox that is wider than the launch asked for."""
    asked = config.get("sandbox_workspace_write")
    asked = dict(asked) if isinstance(asked, dict) else {}
    for key, value in config.items():
        if key.startswith("sandbox_workspace_write."):
            asked[key.partition(".")[2]] = value
    if "writable_roots" in asked:
        allowed = {Path(root).resolve() for root in (*asked["writable_roots"], cwd)}
        extra = [root for root in sandbox.get("writableRoots", []) if Path(root).resolve() not in allowed]
        if extra:
            raise Fatal(f"the thread may also write to {', '.join(extra)}")
    for key, applied in (("exclude_slash_tmp", "excludeSlashTmp"), ("exclude_tmpdir_env_var", "excludeTmpdirEnvVar")):
        if asked.get(key) is True and sandbox.get(applied) is not True:
            raise Fatal(f"the thread's sandbox did not apply {key}")
    if asked.get("network_access") is False and sandbox.get("networkAccess") is True:
        raise Fatal("the thread's sandbox has network access")


def _shown(text: str) -> str:
    """Text from the thread without the control characters that could drive the terminal."""
    return _CONTROL.sub("", _ESCAPE.sub("", text.replace("\r\n", "\n")))


def show(text: str) -> None:
    output.raw(Untagged.SESSION_PANE, _shown(text))


class Lines:
    """Turns pane keystrokes into submitted texts, echoing what is typed."""

    def __init__(self, echo) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._echo = echo
        self._raw = ""

    def feed(self, data: bytes) -> None:
        text = self._decoder.decode(data).replace("\r", "\n")
        self._raw += text
        self._echo(_shown(text.replace("\x7f", "")))

    @property
    def complete(self) -> bool:
        return self._raw.endswith("\n") and self._raw.count(_PASTE_ON) <= self._raw.count(_PASTE_OFF)

    @property
    def empty(self) -> bool:
        """Refuse an undecoded or edited draft, even when it might display empty."""
        return not self._raw and not self._decoder.getstate()[0]

    def take(self) -> str:
        """The submitted text; an earlier Enter inside a burst stays a line break."""
        raw, self._raw = _ESCAPE.sub("", self._raw), ""
        kept: list[str] = []
        for char in raw:
            if char in "\x7f\x08":
                if kept:
                    kept.pop()
            elif char == "\x15":
                while kept and kept[-1] != "\n":
                    kept.pop()
            elif char == "\n" or char == "\t" or char >= " ":
                kept.append(char)
        return "".join(kept).strip()


def pane_input_empty(descriptor: int, lines: Lines, arrived: asyncio.Queue, session: Session) -> bool:
    """Prove no line, queued bytes, submitted prompt, or kernel input is pending."""
    import array
    import fcntl
    import termios

    if (
        not os.isatty(descriptor)
        or not session._opened
        or session.stop.is_set()
        or session.client is None
        or session.turn is not None
        or session.queue
        or session._flushing.locked()
        or not lines.empty
        or not arrived.empty()
    ):
        return False
    try:
        pending = array.array("i", [0])
        fcntl.ioctl(descriptor, termios.FIONREAD, pending, True)
        return pending[0] == 0
    except (OSError, ValueError, AttributeError):
        return False


class Session:
    """One session's thread in the shared daemon, for the life of this process."""

    def __init__(self, options: Options, target: str | None, name: str, cwd: str, daemon: Path) -> None:
        self.options, self.name, self.cwd, self.daemon = options, name, cwd, daemon
        self.thread = target
        self.turn: str | None = None
        self.queue: deque[str] = deque()
        self.stop = asyncio.Event()
        self.client: Client | None = None
        self._flushing = asyncio.Lock()
        self._sent: deque[str] = deque(maxlen=20)
        self._saved = False
        """Whether the slot record holds the thread's rollout, without which it cannot be resumed."""
        self._published = False
        self._opened = False

    async def open(self) -> None:
        self.client = client = await Client.open(self.daemon)
        self.turn = None
        params = thread_params(self.options, os.environ, self.cwd)
        if self.thread is None:
            result = await client.call("thread/start", params)
        else:
            result = await client.call("thread/resume", {"threadId": self.thread, "excludeTurns": True, **params})
        thread = prove(result, self.options, self.cwd, self.thread)
        first = self.thread is None
        self.thread = thread["id"]
        if self.thread not in await codex_daemon.loaded_threads(client):
            raise Fatal("the shared daemon did not list the resumed thread")
        if thread.get("name") != self.name:
            await client.call("thread/name/set", {"threadId": self.thread, "name": self.name})
        publish_thread(self.thread, os.environ)
        self._published = True
        await self.confirm(thread.get("path"))
        pane = os.environ.get("TMUX_PANE", "")
        if pane.startswith("%") and (failure := await asyncio.to_thread(write_pane_binding, self.thread, pane)):
            output.warning(Tag.SESSION, "session", f"The pane was not recorded for this thread: {failure}")
        self._opened = True
        state = "new" if first else "resumed"
        show(f"Codex thread {self.thread} ({state}, {result.get('model')}) runs in the shared daemon.")
        show("Prompt it here or from any client of this account. /quit closes this client.")

    async def confirm(self, rollout: object) -> None:
        """Bind the slot to the exact thread, from a child so the launch's control bridge can check its parent."""
        saved = isinstance(rollout, str) and Path(rollout).is_file()
        if self._saved and saved:
            return
        event = {
            "hook_event_name": "SessionStart",
            "session_id": self.thread,
            "cwd": self.cwd,
            "transcript_path": rollout if saved else None,
        }
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "ai_cli.main",
            "internal",
            "codex-session-confirm",
            HEADLESS_FLAG,
            stdin=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(_CONFIRM_SECONDS):
                await child.communicate(json.dumps(event).encode())
        except TimeoutError:
            pass
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        if child.returncode != 0:
            raise Fatal("the session slot did not accept this thread")
        self._saved = saved

    async def _call(self, method: str, **params: object) -> dict:
        if self.client is None:
            raise DaemonLost("the Codex daemon is not connected")
        return await self.client.call(method, {"threadId": self.thread, **params})

    async def prompt(self, text: str) -> None:
        self.queue.append(text)
        await self.flush()

    async def flush(self) -> None:
        """Send waiting prompts; one the daemon refuses now is sent again when the turn ends."""
        async with self._flushing:
            await self._flush()

    async def _start(self, message: list[dict]) -> None:
        turn = (await self._call("turn/start", input=message)).get("turn")
        if isinstance(turn, dict) and isinstance(turn.get("id"), str):
            self.turn = turn["id"]

    async def _flush(self) -> None:
        while self.queue and self.client is not None:
            text = self.queue[0]
            message = [{"type": "text", "text": text, "text_elements": []}]
            self._sent.append(text)
            try:
                if self.turn is not None:
                    try:
                        await self._call("turn/steer", expectedTurnId=self.turn, input=message)
                    except Refused:
                        await self._start(message)
                else:
                    await self._start(message)
            except Refused as exc:
                show(f"Codex did not take the prompt yet: {exc}")
                return
            except DaemonLost:
                return
            self.queue.popleft()

    async def submit(self, text: str) -> None:
        if not text:
            return
        command = _COMMAND.fullmatch(text)
        if command is None:
            await self.prompt(text)
            return
        verb, argument = command[1], (command[2] or "").strip()
        try:
            if verb in {"quit", "exit"}:
                self.stop.set()
            elif verb == "compact":
                await self._call("thread/compact/start")
            elif verb == "goal" and argument == "clear":
                await self._call("thread/goal/clear")
                show("Goal cleared.")
            elif verb == "goal" and argument:
                await self._call("thread/goal/set", objective=argument)
                show("Goal set.")
            elif verb == "rename" and argument:
                await self._call("thread/name/set", name=argument)
            else:
                show(f"/{verb} works only in the terminal UI. Here: /compact, /goal TEXT, /goal clear, /rename, /quit.")
        except (Refused, DaemonLost) as exc:
            show(f"/{verb} failed: {exc}")

    async def interrupt(self) -> None:
        if self.turn is None:
            show("No turn is running. /quit closes this client.")
            return
        with contextlib.suppress(Refused, DaemonLost):
            await self._call("turn/interrupt", turnId=self.turn)

    async def handle(self, frame: dict) -> bool:
        """Act on one event; ``False`` when the thread must be opened again."""
        params = frame.get("params")
        if not isinstance(params, dict) or params.get("threadId") != self.thread:
            return True
        method = frame["method"]
        if "id" in frame:
            show("Codex waits for an answer that this pane cannot give. Open the session in another client.")
        elif method == "turn/started":
            self.turn = params["turn"]["id"]
        elif method == "turn/completed":
            self.turn = None
            turn = params["turn"]
            if turn.get("status") != "completed":
                error = turn.get("error")
                detail = error.get("message", "") if isinstance(error, dict) else ""
                show(f"Turn {turn.get('status')}. {detail}".rstrip())
            if not self._saved:
                read = await self._call("thread/read", includeTurns=False)
                await self.confirm(read.get("thread", {}).get("path"))
            await self.flush()
        elif method == "item/completed":
            self._item(params["item"])
        elif method in {"error", "warning"}:
            error = params.get("error")
            show(str(params.get("message") or (error.get("message") if isinstance(error, dict) else "") or method))
        elif method in {"thread/archived", "thread/deleted"}:
            show("Another client removed this thread, so the session ends.")
            self.stop.set()
        elif method == "thread/closed":
            return False
        return True

    def _item(self, item: dict) -> None:
        kind = item.get("type")
        if kind == "agentMessage":
            show(f"\n{item.get('text', '')}\n")
        elif kind == "commandExecution":
            code = item.get("exitCode")
            show(f"$ {item.get('command', '')}" + (f"  (exit {code})" if code else ""))
        elif kind == "userMessage":
            text = "\n".join(part.get("text", "") for part in item.get("content", []) if part.get("type") == "text")
            if text in self._sent:
                self._sent.remove(text)
            elif text:
                show(f"> {text}")

    async def _events(self, client: Client) -> None:
        while (frame := await client.events.get()) is not None:
            if not await self.handle(frame):
                return

    async def run(self, first_prompt: str | None) -> None:
        """Keep the thread open until the session is stopped, connecting again after a loss."""
        if first_prompt:
            self.queue.append(first_prompt)
        failures = 0
        while not self.stop.is_set():
            try:
                await self.open()
                failures = 0
                await self.flush()
                assert self.client is not None
                await self._events(self.client)
            except DaemonLost as exc:
                if not self._opened and os.environ.get("AI_CLI_CODEX_PINNED_FALLBACK"):
                    raise Fatal("the shared daemon could not confirm the pinned thread") from exc
                show(f"{exc}.")
            except Refused as exc:
                raise Fatal(f"the Codex daemon refused to open the thread: {exc}") from exc
            finally:
                client, self.client = self.client, None
                if client is not None:
                    await client.close()
            if self.stop.is_set():
                return
            delay = RECONNECT_SECONDS[min(failures, len(RECONNECT_SECONDS) - 1)]
            failures += 1
            show(f"The Codex daemon connection ended. Connecting again in {delay}s.")
            await asyncio.sleep(delay)


async def _read_pane(session: Session, descriptor: int) -> None:
    loop = asyncio.get_running_loop()
    arrived: asyncio.Queue[bytes] = asyncio.Queue()

    def readable() -> None:
        try:
            data = os.read(descriptor, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(descriptor)
        arrived.put_nowait(data)

    lines = Lines(lambda text: output.raw(Untagged.SESSION_PANE, text, nl=False))
    loop.add_reader(descriptor, readable)
    from . import codex_headless_readiness

    readiness = await codex_headless_readiness.start(
        lambda: session.thread, lambda: pane_input_empty(descriptor, lines, arrived, session)
    )
    try:
        while True:
            try:
                async with asyncio.timeout(SETTLE_SECONDS if lines.complete else None):
                    data = await arrived.get()
            except TimeoutError:
                await session.submit(lines.take())
                continue
            if not data:
                return
            lines.feed(data)
    finally:
        loop.remove_reader(descriptor)
        if readiness is not None:
            await readiness.close()


@contextlib.contextmanager
def _pane_input(descriptor: int):
    """Read keys as they come; long pastes would be cut at the terminal's own line limit."""
    import termios
    import tty

    saved = termios.tcgetattr(descriptor)
    tty.setcbreak(descriptor)
    output.raw(Untagged.TERMINAL_CONTROL, _PASTE_ENABLE, nl=False)
    try:
        yield
    finally:
        output.raw(Untagged.TERMINAL_CONTROL, _PASTE_DISABLE, nl=False)
        termios.tcsetattr(descriptor, termios.TCSADRAIN, saved)


async def drive(session: Session, first_prompt: str | None) -> int:
    """Run the session; the exit status is 0 for a stop asked for here, else the signal's."""
    loop = asyncio.get_running_loop()
    ended = 0
    tasks: set[asyncio.Task] = set()

    def stop(number: int) -> None:
        nonlocal ended
        ended = 128 + number
        session.stop.set()

    def interrupt() -> None:
        task = asyncio.create_task(session.interrupt())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    for number in (signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(number, stop, number)
    loop.add_signal_handler(signal.SIGINT, interrupt)
    running = asyncio.create_task(session.run(first_prompt))
    stopping = asyncio.create_task(session.stop.wait())
    reading = asyncio.create_task(_read_pane(session, sys.stdin.fileno())) if sys.stdin.isatty() else None
    watched = {running, stopping} | ({reading} if reading else set())
    while not (running.done() or stopping.done()):
        done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
        if reading is not None and reading in done:
            watched.discard(reading)
            if reading.exception() is not None:
                break
    everything: list[asyncio.Task[Any]] = [task for task in (running, stopping, reading, *tasks) if task is not None]
    for task in everything:
        task.cancel()
    results = await asyncio.gather(*everything, return_exceptions=True)
    if session.thread is not None and session._published:
        thread_file(session.thread).unlink(missing_ok=True)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return ended


def command(target: str, args: Sequence[str]) -> list[str]:
    """The driver's own command line, which the launch trampoline execs."""
    return [sys.executable, "-m", "ai_cli.codex_headless", target, *args]


async def terminal_fallback(session: Session) -> bool:
    """Exec the pinned terminal only after the failed shared attempt is proved absent."""
    import subprocess

    import psutil

    from . import codex_session, session_restart
    from .session_launch.terminal import _exec_handoff

    raw = os.environ.pop(codex_session.FALLBACK_ENV, "")
    try:
        plan = json.loads(raw)
        fields = ("session", "thread", "version", "config", "publisher")
        arrays = ("server_config", "permissions", "workspace", "model_flags", "extra", "tui_extra")
        if (
            not isinstance(plan, dict)
            or any(not isinstance(plan.get(key), str) for key in fields)
            or any(
                not isinstance(plan.get(key), list) or any(not isinstance(x, str) for x in plan[key]) for key in arrays
            )
            or plan["thread"] != session.thread
            or not codex_session._thread_id(plan["thread"])
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", plan["version"])
        ):
            return False
        pid = os.getpid()
        started = psutil.Process(pid).create_time()

        async def proved() -> bool:
            client = await Client.open(session.daemon)
            try:
                return await session_restart.codex_terminal_fallback_proved(
                    client, plan["session"], plan["thread"], pid, started
                )
            finally:
                await client.close()

        if not await proved():
            return False
        if plan["publisher"]:
            os.environ[codex_session.PUBLISHER_ENV] = plan["publisher"]
        attached = codex_session._publisher_attach(plan["session"], plan["config"], plan["server_config"])
        if not await proved():
            return False
        version = subprocess.run(["codex", "--version"], capture_output=True, text=True, check=False, timeout=10)
        if version.returncode or version.stdout.strip() != f"codex-cli {plan['version']}":
            return False
        cmd = codex_session.terminal_resume_command(
            plan["config"],
            plan["thread"],
            attached=attached,
            permissions=plan["permissions"],
            workspace=plan["workspace"],
            model_flags=plan["model_flags"],
            extra=plan["tui_extra"] if attached else plan["extra"],
        )
        if not session_restart.codex_pinned_launch_mode(plan["session"], plan["thread"]):
            return False
        _exec_handoff(cmd[0], cmd)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        DaemonLost,
        Refused,
        session_restart.Refusal,
        psutil.Error,
        subprocess.SubprocessError,
    ):
        return False
    return False


def main(argv: list[str]) -> int:
    target, args = argv[0], argv[1:]
    options = parse_options(args)
    prompt = _take_prompt() or options.prompt
    session = Session(
        options,
        None if target == "new" else target,
        os.environ.get(SESSION_NAME_ENV, "").strip() or Path.cwd().name,
        str(Path.cwd()),
        codex_daemon.socket_path(),
    )
    try:
        with _pane_input(sys.stdin.fileno()) if sys.stdin.isatty() else contextlib.nullcontext():
            return asyncio.run(drive(session, prompt))
    except Fatal as exc:
        output.error(Tag.SESSION, "session", f"Headless Codex session stopped: {exc}.")
        if (
            not session._opened
            and os.environ.get("AI_CLI_CODEX_PINNED_FALLBACK")
            and not asyncio.run(terminal_fallback(session))
        ):
            output.error(Tag.SESSION, "session", "Terminal fallback was not proved; the session remains stopped.")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
