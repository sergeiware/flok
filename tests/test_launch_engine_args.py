"""Argument delivery through the public launcher and its supervisor recovery path."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_naming import stub_identity
from process_ownership import bounded_supervisor, reap, spawn_owned

from ai_cli import config, session_commands, session_registry
from ai_cli.session_launch import terminal
from ai_cli.tmux_ownership import TmuxSessionIdentity

TITLE = "myproject-tst-1"
EXTRA = ["--model", "fixture-model", "--", "prompt with 'quotes' and $HOME"]

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="POSIX launcher and supervisor fixtures"),
    pytest.mark.usefixtures("refuse_the_hosts_naming_registry"),
]


@pytest.fixture
def launch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = tmp_path / "bin"
    tools.mkdir()
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AI_CLI_SKIP_DIRENV", "1")
    monkeypatch.setattr("ai_cli.session.get_project_prefix", lambda: "myproject")
    monkeypatch.setattr("ai_cli.session.is_current_project_resolved", lambda: True)
    monkeypatch.setattr(config, "get_current_project_name", lambda: "myproject")
    monkeypatch.setattr("ai_cli.tmux_setup.tmux_runs", lambda *a, **kw: True)
    monkeypatch.setattr(session_registry, "_local_session_alive", lambda *_: False)
    monkeypatch.setattr("ai_cli.session_launch.terminal._name_new_codex_session", lambda *a, **kw: None)
    monkeypatch.setattr("ai_cli.session_launch.terminal._session_wake_watch_loop", lambda *a: None)
    monkeypatch.setattr("ai_cli.session_launch.terminal._refresh_claude_plugins", lambda: None)
    monkeypatch.setattr("ai_cli.session_launch.terminal._runs_on_pty", lambda *a, **kw: False)
    monkeypatch.setattr("ai_cli.iterm2._emit_iterm2_profile_setup", lambda *a, **kw: None)
    session = ""
    monkeypatch.setattr(
        "ai_cli.tmux_ownership.capture_tmux_session_identity",
        lambda _target, *, expected_generation, **kw: TmuxSessionIdentity("$42", session, expected_generation),
    )
    started = tmp_path / "engine-argv.json"
    for name in ("claude", "codex", "pi"):
        engine = tools / name
        engine.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('codex-cli 0.172.0')\n"
            "    sys.exit(0)\n"
            "if sys.argv[1:] == ['--help']:\n"
            "    sys.exit(0)\n"
            f"out = Path({str(started)!r})\n"
            "pending = out.with_suffix('.tmp')\n"
            "pending.write_text(json.dumps(sys.argv[1:]))\n"
            "pending.replace(out)\n"
        )
        engine.chmod(0o700)

    commands = []
    real_run = subprocess.run

    def run(argv, *args, **kwargs):
        if argv[0] == "tmux":
            if "new-session" in argv:
                commands.append(argv[argv.index("--") + 1 :])
            if "list-panes" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="0\n", stderr="")
            return subprocess.CompletedProcess(argv, int("has-session" in argv), stdout="$42\n", stderr="")
        return real_run(argv, *args, **kwargs)

    def exec_engine(_file, argv, **_kwargs):
        commands.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(terminal, "_exec_handoff", exec_engine)

    def exec_tmux(_argv):
        raise SystemExit(0)

    monkeypatch.setattr(terminal, "_exec_tmux", exec_tmux)

    def invoke(engine, *flags):
        nonlocal session
        session = f"{engine}-{TITLE}"
        settings = {"machine": {"host_id": "test-host"}}
        with stub_identity(engine, TITLE):
            code, out, err = run_cli(["ai", engine, "1", "-W", "-D", *flags, "--", *EXTRA], config=settings)
        assert code == 0, out + err
        (command,) = commands
        return command, started, tools

    return invoke


@pytest.mark.parametrize("engine", ["c", "cx", "p"])
@pytest.mark.parametrize("mode", ["--bare", "--once"])
def test_engine_receives_extra_args_and_launch_recipe_replays_them(launch, engine, mode):
    flags = [mode, "--detached"] if mode == "--once" else [mode]
    command, started, _ = launch(engine, *flags)
    command[0] = shutil.which(command[0])
    if mode == "--bare":
        command.insert(0, sys.executable)
    child = spawn_owned(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _, err = child.communicate(timeout=10)
        assert child.returncode == 0, err
    finally:
        reap(child)

    assert json.loads(started.read_text())[-len(EXTRA) :] == EXTRA
    (record,) = session_registry.load_registry()["sessions"]
    assert record["boot_recipe"]["extra_args"] == EXTRA
    assert record["boot_recipe"]["argv"][-(len(EXTRA) + 1) :] == ["--", *EXTRA]


@pytest.mark.real_tmux
@pytest.mark.parametrize(
    ("engine", "metadata_key", "pinned"),
    [("c", "claude_args", False), ("cx", "codex_args", False), ("p", "pi_args", False), ("cx", "codex_args", True)],
)
@pytest.mark.parametrize("regenerate", [False, True], ids=["persistent", "regenerated"])
def test_supervisor_starts_engine_and_recovers_args(
    launch, tmp_path, monkeypatch, engine, metadata_key, pinned, regenerate
):
    python = sys.executable
    if pinned:
        trampoline = tmp_path / "pin-trampoline"
        trampoline.write_text(
            f"#!{python}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "if sys.argv[1:4] == ['-m', 'ai_cli.codex_session', 'launch']:\n"
            f"    Path({str(tmp_path / 'engine-argv.json')!r}).write_text(json.dumps(sys.argv[4:]))\n"
            "else:\n"
            f"    os.execv({python!r}, [{python!r}, *sys.argv[1:]])\n"
        )
        trampoline.chmod(0o700)
        monkeypatch.setattr(sys, "executable", str(trampoline))
    command, started, tools = launch(engine)
    script = Path(command[-1])
    session = f"{engine}-{TITLE}"
    meta = config.get_xdg_state_home() / f"session-meta-{session}.json"
    if pinned:
        request = meta.parent / "restart-session" / f"{session}.request.json"
        request.parent.mkdir(parents=True, exist_ok=True)
        request.write_text("{}")
    generation = tmp_path / "generation.json"
    ai = tools / "ai"
    ai.write_text(
        f"#!{python}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['sessions', '_begin']:\n"
        f"    Path({str(generation)!r}).write_text(args[args.index('--launch-metadata') + 1])\n"
        "    os.execv(sys.executable, [sys.executable, '-m', 'ai_cli.main', *args])\n"
        "elif args[:2] == ['internal', 'get-version']:\n"
        "    print('unknown')\n"
        "elif args[:2] == ['internal', 'acquire-generation-lease']:\n"
        "    sys.exit(1)\n"
        "elif args[:2] == ['internal', 'codex-restart-pin']:\n"
        "    print('fixture-thread 0.172.0')\n"
    )
    tmux = tools / "tmux"
    tmux.write_text("#!/bin/sh\nexit 0\n")
    for tool in (ai, tmux):
        tool.chmod(0o700)
    with (tmp_path / "supervisor.log").open("w+") as log:

        def observe():
            with bounded_supervisor(script, log, default_lifetime=30) as child:
                until = time.monotonic() + 15
                while time.monotonic() < until and child.poll() is None:
                    if started.exists() and generation.exists() and meta.exists():
                        return (
                            json.loads(started.read_text()),
                            json.loads(meta.read_text()),
                            generation.read_text(),
                        )
                    time.sleep(0.05)
                log.seek(0)
                pytest.fail(log.read())

        delivered, metadata, recovery = observe()
        if regenerate:
            started.rename(tmp_path / "original-engine-argv.json")
            generation.rename(tmp_path / "original-generation.json")
            if engine == "cx":
                metadata[metadata_key] = ["--event-completion", *metadata[metadata_key]]
                if not pinned:
                    script.with_suffix(".codex.json").rename(tmp_path / "original-codex-slot.json")
            meta.write_text(json.dumps(metadata))
            old = script.stat()
            script.rename(tmp_path / "original-script.sh")
            code, out, err = run_cli(["ai", "internal", "refresh-template", session])
            assert code == 0, out + err
            first = script.stat()
            assert first.st_ino != old.st_ino
            code, out, err = run_cli(["ai", "internal", "refresh-template", session])
            assert code == 0, out + err
            second = script.stat()
            assert (first.st_ino, first.st_mtime_ns) == (second.st_ino, second.st_mtime_ns)
            delivered, metadata, recovery = observe()

    assert metadata[metadata_key] == EXTRA
    recovered = {}

    def begin(_name, *, recovery_recipe, **_kwargs):
        recovered.update(recovery_recipe)
        return "fixture-generation"

    monkeypatch.setattr(session_commands.state, "begin", begin)
    code, out, err = run_cli(["ai", "sessions", "_begin", session, "--launch-metadata", recovery])
    assert code == 0, out + err
    assert recovered["extra_args"] == EXTRA
    assert recovered["argv"][-(len(EXTRA) + 1) :] == ["--", *EXTRA]
    if pinned:
        assert delivered[-(len(EXTRA) + 1) :] == ["--", *EXTRA]
        assert delivered[-(len(EXTRA) + 5) : -(len(EXTRA) + 1)] == [
            "--expected-thread",
            "fixture-thread",
            "--expected-version",
            "0.172.0",
        ]
    elif engine == "c":
        model = delivered.index("--model")
        name = delivered.index("--name")
        separator = delivered.index("--")
        assert delivered[model:name] == EXTRA[:2]
        assert delivered[name:separator] == ["--name", TITLE]
        assert delivered[separator:] == EXTRA[2:]
    else:
        assert delivered[-len(EXTRA) :] == EXTRA


def test_supervisor_recovery_rejects_invalid_engine_args():
    session = f"c-{TITLE}"
    metadata = {
        "engine": "c",
        "ai_name": TITLE,
        "session": session,
        "project_prefix": "myproject",
        "extra_args": "--model",
    }
    code, _, err = run_cli(["ai", "sessions", "_begin", session, "--launch-metadata", json.dumps(metadata)])
    assert code == 1
    assert "invalid engine arguments in launch metadata" in err
    assert session_registry.load_registry()["sessions"] == []
