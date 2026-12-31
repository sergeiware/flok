"""Resuming a Codex thread through a publisher's app-server must not carry permission flags.

Codex refuses permission overrides when the TUI resumes a task over ``--remote``, so the
policy moves to the app-server the publisher starts. A launch without a publisher keeps the flags.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from itertools import pairwise
from pathlib import Path

import pytest

if os.name == "posix":
    import pty

from ai_cli import codex_session, config, launch_permissions
from ai_cli.session_launch import terminal as launch_terminal
from ai_cli.session_launch.engine_command import _bare_engine_command

UNLOCKED = "--dangerously-bypass-approvals-and-sandbox"
REMOTE = ["--remote", "unix:///run/session-1.sock"]


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the launch trampoline execs only on POSIX")


class _Handoff(Exception):
    pass


@pytest.fixture
def launched(monkeypatch, tmp_path):
    """Run the trampoline ``launch`` operation and return (exec command, server config seen)."""
    seen: dict[str, object] = {}
    for name in (codex_session.SLOT_RECORD_ENV, codex_session.LAUNCH_TOKEN_ENV, codex_session.ATTACHED_ENV):
        monkeypatch.setenv(name, "restored-after-test")

    def run(
        *,
        attach: list[str] | None,
        thread: str,
        extra: list[str] = (),
        sandbox: bool = False,
        pinned: bool = False,
        version: str | None = None,
    ):
        def fake_attach(slot, config, server_config=(), *, headless=False):
            seen["server_config"] = list(server_config)
            return attach

        def fake_handoff(_prog, command):
            seen["command"] = list(command)
            raise _Handoff

        monkeypatch.setattr(codex_session, "_publisher_attach", fake_attach)
        monkeypatch.setattr(
            codex_session,
            "prepare",
            lambda *a, **k: (thread, "hooks=1", str(tmp_path / "slot.json"), "token"),
        )
        monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda *a, **k: ["--no-daemon"])
        monkeypatch.setattr(codex_session, "_take_prompt", lambda: None)
        monkeypatch.setattr("ai_cli.codex_control.start", lambda *_a, **_k: None)
        monkeypatch.setattr(launch_terminal, "_exec_handoff", fake_handoff)
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="codex-cli 0.174.0\n")
        )
        argv = ["launch", str(tmp_path), str(tmp_path / "r"), "session-1", "false", "tmux"]
        if sandbox:
            argv.append("-s")
        if pinned:
            argv.extend(["--expected-thread", thread])
        if version is not None:
            argv.extend(["--expected-version", version])
        argv += ["--", *extra] if extra else []
        with pytest.raises(_Handoff):
            codex_session.main(argv)
        return seen["command"], seen["server_config"]

    return run


def test_pinned_headless_mode_drives_the_launcher(launched, monkeypatch):
    thread = "11111111-2222-3333-4444-555555555555"
    seen = []

    def mode(session, target, *, headless):
        seen.append((session, target, headless))
        return True

    monkeypatch.setattr(codex_session, "pinned_headless_mode", mode)
    command, _ = launched(attach=None, thread=thread, pinned=True)
    assert seen == [("session-1", thread, False)]
    assert command[1:4] == ["-m", "ai_cli.codex_headless", thread]


def test_pinned_headless_launcher_passes_a_fallback_plan_for_the_same_thread(launched, monkeypatch):
    import json
    import os

    thread = "11111111-2222-3333-4444-555555555555"
    monkeypatch.delenv(codex_session.FALLBACK_ENV, raising=False)
    monkeypatch.setattr(codex_session, "pinned_headless_mode", lambda *_args, **_kwargs: True)
    launched(attach=None, thread=thread, pinned=True, version="0.174.0")
    plan = json.loads(os.environ[codex_session.FALLBACK_ENV])
    assert (plan["session"], plan["thread"], plan["version"]) == ("session-1", thread, "0.174.0")
    assert plan["config"] == "hooks=1"


def test_given_publisher_attach_when_resuming_a_thread_then_tui_gets_no_permission_flags(launched):
    command, server_config = launched(attach=REMOTE, thread="11111111-2222-3333-4444-555555555555")

    assert UNLOCKED not in command and "--sandbox" not in command
    assert command[command.index("resume") + 1 : command.index("resume") + 3] == REMOTE
    assert server_config == ["-c", 'approval_policy="never"', "-c", 'sandbox_mode="danger-full-access"']


def test_given_publisher_attach_and_sandbox_when_resuming_then_server_is_sandboxed_not_unlocked(launched):
    command, server_config = launched(attach=REMOTE, thread="11111111-2222-3333-4444-555555555555", sandbox=True)

    assert "--sandbox" not in command and UNLOCKED not in command
    assert server_config == ["-c", 'sandbox_mode="workspace-write"']


def test_given_no_publisher_when_resuming_a_thread_then_permission_flags_stay_on_the_command(launched):
    command, _ = launched(attach=None, thread="11111111-2222-3333-4444-555555555555")
    assert UNLOCKED in command and command.index(UNLOCKED) < command.index("resume")

    command, _ = launched(attach=None, thread="11111111-2222-3333-4444-555555555555", sandbox=True)
    assert command[command.index("--sandbox") : command.index("--sandbox") + 2] == ["--sandbox", "workspace-write"]


def test_given_publisher_attach_when_launching_a_fresh_thread_then_no_resume_and_no_flags(launched):
    command, _ = launched(attach=REMOTE, thread="new")

    assert "resume" not in command and UNLOCKED not in command


@pytest.fixture
def socket_dir():
    """A private directory short enough for a Unix socket path, whatever TMPDIR is."""
    with tempfile.TemporaryDirectory(prefix="cx-", dir="/tmp") as path:
        yield Path(path)


@pytest.mark.skipif(shutil.which("codex") is None, reason="requires the Codex CLI")
@pytest.mark.parametrize(
    ("sandbox", "extra", "expected"),
    [
        (False, [], "danger-full-access"),
        (True, [], "workspace-write"),
        (True, ["--sandbox", "read-only"], "read-only"),
    ],
    ids=["unrestricted", "sandboxed-with-scoped-root", "explicit-read-only"],
)
def test_given_fresh_remote_thread_when_launched_then_first_turn_uses_selected_policy(
    launched, tmp_path, socket_dir, monkeypatch, sandbox, extra, expected
):
    """Exercise the real TUI-to-server boundary, not just the assembled argument list."""
    shared_root = tmp_path / "shared-state"
    shared_root.mkdir()
    monkeypatch.setattr(
        launch_permissions,
        "codex_workspace_config",
        lambda *_: [
            "-c",
            f"sandbox_workspace_write.writable_roots={json.dumps([str(shared_root)])}",
            "-c",
            "sandbox_workspace_write.network_access=false",
        ],
    )
    command, server_config = launched(attach=REMOTE, thread="new", sandbox=sandbox, extra=extra)
    home = tmp_path / "codex-home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    (home / "config.toml").write_text(
        'model = "gpt-5"\nmodel_provider = "mock"\nweb_search = "disabled"\n'
        'sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n'
        '[model_providers.mock]\nname = "mock"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'wire_api = "responses"\nrequires_openai_auth = false\n'
        f'[projects.{json.dumps(str(workspace))}]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CODEX_HOME": str(home), "TERM": "xterm"}
    socket = socket_dir / "server.sock"
    command[command.index("hooks=1")] = 'web_search="disabled"'
    command[command.index(REMOTE[1])] = f"unix://{socket}"
    trampoline = (
        "import json, os, subprocess, sys, time; "
        "from pathlib import Path; "
        "from ai_cli.codex_control import identity; "
        "from ai_cli.codex_policy_gateway import gateway_command; "
        "sock, server_cfg, tui_cmd = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3]); "
        "gw = subprocess.Popen("
        "gateway_command(str(sock), identity(os.getpid()), ['codex', *server_cfg, 'app-server', '--listen', 'stdio://']), "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "deadline = time.monotonic() + 20\n"
        "while not sock.exists() and gw.poll() is None and time.monotonic() < deadline: time.sleep(0.05)\n"
        "assert sock.exists(), 'gateway socket did not start'\n"
        "os.execvp(tui_cmd[0], tui_cmd)"
    )
    terminal = None
    leader = None
    try:
        leader, follower = pty.openpty()
        try:
            terminal = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    trampoline,
                    str(socket),
                    json.dumps(server_config),
                    json.dumps([*command, "--no-alt-screen", "test prompt"]),
                ],
                cwd=workspace,
                env=env,
                stdin=follower,
                stdout=follower,
                stderr=follower,
                start_new_session=True,
            )
        finally:
            os.close(follower)
        deadline = time.monotonic() + 30
        contexts = []
        while time.monotonic() < deadline and terminal.poll() is None:
            if select.select([leader], [], [], 0.1)[0]:
                try:
                    output = os.read(leader, 65536)
                except OSError:
                    break
                if b"\x1b[6n" in output:
                    os.write(leader, b"\x1b[1;1R")
            for path in (home / "sessions").rglob("rollout-*.jsonl"):
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if row.get("type") == "turn_context":
                        contexts.append(row["payload"])
            if contexts:
                break
        assert contexts, "test TUI did not persist its first turn"
        policy = contexts[-1]["sandbox_policy"]
        assert policy["type"] == expected
        if expected == "workspace-write":
            assert str(shared_root) in policy["writable_roots"]
            assert policy["network_access"] is False
        elif expected == "danger-full-access":
            assert contexts[-1]["approval_policy"] == "never"
        if sandbox:
            assert contexts[-1]["approval_policy"] == "on-request"
    finally:
        if terminal is not None and terminal.poll() is None:
            os.killpg(terminal.pid, signal.SIGTERM)
            try:
                terminal.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(terminal.pid, signal.SIGKILL)
                terminal.wait(timeout=3)
        if leader is not None:
            os.close(leader)


@pytest.mark.skipif(shutil.which("codex") is None, reason="requires the Codex CLI")
@pytest.mark.parametrize(
    ("attached", "sandbox", "extra", "expected"),
    [
        (True, False, [], "danger-full-access"),
        (True, True, [], "workspace-write"),
        (True, True, ["--sandbox", "read-only"], "read-only"),
        (True, True, ["-c", 'sandbox_mode="read-only"'], "read-only"),
        (False, True, [], "workspace-write"),
    ],
    ids=[
        "unrestricted-control",
        "sandboxed-launch",
        "explicit-read-only",
        "config-read-only",
        "standalone-sandboxed-control",
    ],
)
def test_given_resumed_thread_when_launched_then_turn_uses_selected_policy(
    launched, tmp_path, socket_dir, attached, sandbox, extra, expected
):
    """A previously unrestricted thread must obey a later launch's selected policy."""
    home, workspace, socket = tmp_path / "home", tmp_path / "workspace", socket_dir / "server.sock"
    home.mkdir()
    workspace.mkdir()
    (home / "config.toml").write_text(
        'model = "gpt-5"\nmodel_provider = "mock"\nweb_search = "disabled"\n'
        '[model_providers.mock]\nname = "mock"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'wire_api = "responses"\nrequires_openai_auth = false\n'
        f'[projects.{json.dumps(str(workspace))}]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CODEX_HOME": str(home), "TERM": "xterm"}
    processes = []
    leaders = []

    def stop(process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)

    def server(config):
        if socket.exists():
            socket.unlink()
        process = subprocess.Popen(
            ["codex", *config, "app-server", "--listen", f"unix://{socket}"],
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        processes.append(process)
        deadline = time.monotonic() + 20
        while not socket.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert socket.exists(), "test app-server did not start"
        return process

    def rollout():
        rows = []
        for path in (home / "sessions").rglob("rollout-*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows

    def terminal(args, previous):
        leader, follower = pty.openpty()
        leaders.append(leader)
        try:
            process = subprocess.Popen(
                args,
                cwd=workspace,
                env=env,
                stdin=follower,
                stdout=follower,
                stderr=follower,
                start_new_session=True,
            )
        finally:
            os.close(follower)
        processes.append(process)
        deadline = time.monotonic() + 30
        output_tail = bytearray()
        while time.monotonic() < deadline and process.poll() is None:
            if select.select([leader], [], [], 0.1)[0]:
                try:
                    output = os.read(leader, 65536)
                except OSError:
                    break
                output_tail.extend(output)
                del output_tail[:-4096]
                if b"\x1b[6n" in output:
                    os.write(leader, b"\x1b[1;1R")
            contexts = [row["payload"] for row in rollout() if row.get("type") == "turn_context"]
            if len(contexts) > previous:
                return process, contexts
        pytest.fail(f"test TUI did not persist the expected turn: {output_tail.decode(errors='replace')!r}")

    try:
        initial_server = server(["-c", 'approval_policy="never"', "-c", 'sandbox_mode="danger-full-access"'])
        initial_tui, first = terminal(
            ["codex", UNLOCKED, "--remote", f"unix://{socket}", "--no-alt-screen", "first"], 0
        )
        assert first[-1]["sandbox_policy"]["type"] == "danger-full-access"
        thread = next(row["payload"]["id"] for row in rollout() if row.get("type") == "session_meta")
        stop(initial_tui)
        stop(initial_server)
        command, server_config = launched(
            attach=REMOTE if attached else None, thread=thread, sandbox=sandbox, extra=extra
        )
        command[command.index("hooks=1")] = 'web_search="disabled"'
        if attached:
            gw_socket = socket_dir / "gateway.sock"
            command[command.index(REMOTE[1])] = f"unix://{gw_socket}"
            trampoline = (
                "import json, os, subprocess, sys, time; "
                "from pathlib import Path; "
                "from ai_cli.codex_control import identity; "
                "from ai_cli.codex_policy_gateway import gateway_command; "
                "sock, server_cfg, tui_cmd = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3]); "
                "gw = subprocess.Popen("
                "gateway_command(str(sock), identity(os.getpid()), ['codex', *server_cfg, 'app-server', '--listen', 'stdio://']), "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                "deadline = time.monotonic() + 20\n"
                "while not sock.exists() and gw.poll() is None and time.monotonic() < deadline: time.sleep(0.05)\n"
                "assert sock.exists(), 'gateway socket did not start'\n"
                "os.execvp(tui_cmd[0], tui_cmd)"
            )
            _, resumed = terminal(
                [
                    sys.executable,
                    "-c",
                    trampoline,
                    str(gw_socket),
                    json.dumps(server_config),
                    json.dumps([*command, "--no-alt-screen", "second"]),
                ],
                len(first),
            )
        else:
            command.remove("--no-daemon")
            _, resumed = terminal([*command, "--no-alt-screen", "second"], len(first))
        assert resumed[-1]["sandbox_policy"]["type"] == expected
    finally:
        for process in reversed(processes):
            stop(process)
        for leader in leaders:
            os.close(leader)


@pytest.mark.parametrize("route", ["standalone", "publisher", "bare"])
def test_given_configured_sandbox_when_launching_then_only_scoped_roots_and_session_identity_are_passed(
    launched, monkeypatch, tmp_path, route
):
    config_path = Path(config.config_file_text())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_SESSION_NAME", "test-session")
    worktree = tmp_path / "r"
    worktree.mkdir()
    roots = [
        Path.home() / ".local" / "state" / "tracker" / "shared-server",
        tmp_path / 'mail "state"',
        tmp_path / 'mail "state"' / "inbox",
        tmp_path / "main" / ".git" / "main-tree-in-use.lock",
    ]
    configured = ["~/.local/state/tracker/shared-server", *map(str, roots[1:])]

    def render():
        if route == "bare":
            monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])
            monkeypatch.setattr(codex_session, "find_thread", lambda _: None)
            return _bare_engine_command("cx", "test-session", worktree, None, "-s", [], sandbox=True)
        command, server = launched(attach=REMOTE if route == "publisher" else None, thread="new", sandbox=True)
        return server if route == "publisher" else command

    for paths in (configured, configured[:1]):
        config_path.write_text(f"[codex.sandbox]\nwritable_roots = {json.dumps(paths)}\n", encoding="utf-8")
        command = render()
        overrides = {
            key: tomllib.loads(f"value = {value}")["value"]
            for flag, arg in pairwise(command)
            if flag == "-c"
            for key, _, value in [arg.partition("=")]
        }
        assert set(overrides["sandbox_workspace_write.writable_roots"]) == {
            str(path.resolve()) for path in [worktree, *roots[: len(paths)]]
        }
        assert overrides["shell_environment_policy.set.AI_SESSION_NAME"] == "test-session"
        assert overrides["shell_environment_policy.set.AGENT_WAKE_SESSION"] == "test-session"
        assert overrides["sandbox_workspace_write.exclude_tmpdir_env_var"] is True
        assert overrides["sandbox_workspace_write.exclude_slash_tmp"] is True


@pytest.mark.parametrize("root", ["~", "/"])
def test_given_broad_configured_root_when_launching_bare_then_refuses(monkeypatch, tmp_path, root):
    config_path = Path(config.config_file_text())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(f"[codex.sandbox]\nwritable_roots = [{json.dumps(root)}]\n", encoding="utf-8")
    monkeypatch.setattr(codex_session, "exclusive_process_flags", lambda: ["--no-daemon"])

    with pytest.raises(launch_permissions.LaunchPermissionError, match="must exclude home and its ancestors"):
        _bare_engine_command("cx", "test-session", tmp_path, None, "-s", [], sandbox=True)


def test_given_per_host_policy_gateway_switch_when_resolved_then_host_overrides_global():
    cfg = {
        "machine": {"host_id": "box-a"},
        "codex": {"policy_gateway": True, "hosts": {"box-a": {"policy_gateway": False}}},
    }
    assert launch_permissions.codex_policy_gateway_enabled(cfg) is False
    cfg_other = {
        "machine": {"host_id": "box-b"},
        "codex": {"policy_gateway": True, "hosts": {"box-a": {"policy_gateway": False}}},
    }
    assert launch_permissions.codex_policy_gateway_enabled(cfg_other) is True
    assert launch_permissions.codex_policy_gateway_enabled({"machine": {"host_id": "box-b"}}) is True
