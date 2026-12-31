"""A server the client's own MCP configuration starts is not background work."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_cli import session_restart as restart

AGENT = 1
STARTED = 1000


def executable(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"binary")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def world(monkeypatch, tmp_path):
    home, cwd = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(restart, "_mcp_allowlist", list)
    children: list[SimpleNamespace] = []
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda pid: SimpleNamespace(children=lambda **kwargs: children, create_time=lambda: STARTED),
    )

    def child(argv, *, pid=10, parent=AGENT, born=STARTED + 9):
        children.append(SimpleNamespace(pid=pid, ppid=lambda: parent, create_time=lambda: born, cmdline=lambda: argv))

    def write(path: Path, value: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def configure(**server):
        write(home / ".claude.json", {"mcpServers": {"graph": server}})

    def plugin(enabled=True, scope="user", project=None, manifest=".mcp.json", **server):
        root = home / "plugin"
        servers = {"tool": server}
        if manifest == ".mcp.json":
            write(root / ".mcp.json", {"mcpServers": servers})
        else:
            write(root / ".claude-plugin" / "plugin.json", {"mcpServers": servers})
        install = {"scope": scope, "installPath": str(root)} | ({"projectPath": str(project)} if project else {})
        write(home / ".claude" / "plugins" / "installed_plugins.json", {"plugins": {"tool@market": [install]}})
        write(home / ".claude" / "settings.json", {"enabledPlugins": {"tool@market": enabled}})

    return SimpleNamespace(cwd=cwd, home=home, root=tmp_path, child=child, configure=configure, plugin=plugin)


def gate(world):
    restart.descendants_gate(AGENT, world.cwd)


def assert_refused(world, program: str, pid: int = 10):
    with pytest.raises(restart.Refusal) as caught:
        gate(world)
    assert caught.value.reason == "background-work"
    assert caught.value.detail == f"unclassified live descendant: {program!r} (pid {pid})"


@pytest.mark.parametrize("joined", [False, True])
def test_given_a_launcher_that_execs_the_named_server_when_gated_then_it_is_allowed(world, joined):
    server = executable(world.root / "bin" / "graph-server")
    named = [f"--binary={server}"] if joined else ["--binary", server]
    world.configure(command=sys.executable, args=["launch.py", "serve", *named])
    world.child([server, "--ui=false"])
    world.child([executable(world.root / "bin" / "helper")], pid=11, parent=10)

    gate(world)


def test_given_a_server_nothing_names_when_gated_then_it_is_refused_with_its_pid(world):
    world.configure(command=sys.executable, args=["launch.py"])
    world.child([executable(world.root / "bin" / "graph-server")], pid=42)

    assert_refused(world, "graph-server", 42)


def test_given_the_named_server_started_long_after_the_client_when_gated_then_it_is_refused(world):
    server = executable(world.root / "bin" / "graph-server")
    world.configure(command=sys.executable, args=["launch.py", "--binary", server])
    world.child([server], born=STARTED + 600)

    assert_refused(world, "graph-server")


@pytest.mark.parametrize("shell", ["bash", "sh", "zsh"])
def test_given_a_background_shell_whose_path_a_server_is_given_when_gated_then_it_is_refused(world, shell):
    path = executable(world.root / "bin" / shell)
    world.configure(command=sys.executable, args=["launch.py", "--shell", path])
    world.child([path, "-c", "sleep 100"])

    assert_refused(world, shell)


@pytest.mark.parametrize("manifest", [".mcp.json", "plugin.json"])
def test_given_an_enabled_plugin_server_when_gated_then_it_is_allowed(world, manifest):
    server = executable(world.home / "plugin" / "bin" / "tool-server")
    world.plugin(manifest=manifest, command="${CLAUDE_PLUGIN_ROOT}/bin/tool-server", args=["serve"])
    world.child([server, "serve"], born=STARTED + 600)

    gate(world)


@pytest.mark.parametrize("case", ["disabled", "other-project"])
def test_given_a_plugin_that_does_not_apply_when_gated_then_its_server_is_refused(world, case):
    server = executable(world.home / "plugin" / "bin" / "tool-server")
    if case == "disabled":
        world.plugin(enabled=False, command=server)
    else:
        world.plugin(scope="local", project=world.root / "elsewhere", command=server)
    world.child([server])

    assert_refused(world, "tool-server")
