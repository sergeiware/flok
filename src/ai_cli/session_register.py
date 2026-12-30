"""Run the configured ``[session_register]`` commands for agent sessions.

A deployment may keep a registry of live agent sessions so other tools can address one
by name. Codex and headless Antigravity hooks run ``command`` inside the client's
process tree. Confined Antigravity launches register through their host bridge.
The launcher runs ``start_command`` for every agent process it starts and
``exit_command`` when a session ends for good.
A failure of a configured command prints one warning and the session carries on.
"""

from __future__ import annotations

import subprocess

from . import config as _config
from . import configured_command, output


def _warn(message: str) -> None:
    output.warning(output.Tag.SESSION, "session", f"Session register skipped: {message}.")


def register(client: str) -> None:
    """Run the configured register command for ``client`` (``codex`` or ``agy``); never raises."""
    _run("command", {"client": client})


def started(name: str, client: str, pid: int, *, session_id: str = "", pane: str = "") -> None:
    """Tell the registry which process runs session ``name``; never raises."""
    _run("start_command", {"name": name, "client": client, "pid": str(pid), "session_id": session_id, "pane": pane})


def ended(name: str, client: str) -> None:
    """Tell the registry that session ``name`` ended for good; never raises."""
    _run("exit_command", {"name": name, "client": client})


def _fill(command: list[str], values: dict[str, str]) -> list[str]:
    argv = []
    for word in command:
        used = [key for key in values if f"{{{key}}}" in word]
        if any(not values[key] for key in used):
            continue
        for key in used:
            word = word.replace(f"{{{key}}}", values[key])
        argv.append(word)
    return argv


def _run(key: str, values: dict[str, str]) -> None:
    try:
        settings = _config.read_session_register_config(_config.load_config(read_only=True))
    except (OSError, ValueError) as exc:
        _warn(f"{exc} (config.toml [session_register])")
        return
    if settings is None or key not in settings:
        return
    argv = _fill(settings[key], values)
    timeout = settings["timeout_seconds"]
    try:
        argv = configured_command.resolve(argv)
        # Output is captured: the hook's stdout is its reply to the client.
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _warn(f"the command timed out after {timeout:g}s")
        return
    except OSError as exc:
        _warn(f"the command could not start ({exc})")
        return
    if result.returncode != 0:
        lines = result.stdout.decode(errors="replace").strip().splitlines()
        _warn(f"the command failed (exit {result.returncode})" + (f": {lines[0]}" if lines else ""))
