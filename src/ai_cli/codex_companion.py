"""Launch the Beads board alongside a Codex terminal pane."""

import os
import re
import subprocess
from pathlib import Path

from . import config, session, tmux_binary
from .launch_reporter import LaunchReporter

_PANE_ID = re.compile(r"%[0-9]+")


def launch() -> None:
    """Pass the launching pane and canonical session identity to the terminal host."""
    pane = os.environ.get("TMUX_PANE", "")
    socket = tmux_binary.active_socket_name()
    name = os.environ.get("AI_SESSION_NAME", "")
    if not socket or not _PANE_ID.fullmatch(pane) or not name:
        return

    reporter = LaunchReporter(quiet=True)
    try:
        launcher = config.read_codex_companion_launcher(
            config.load_config(read_only=True, validate_legacy_relaunch=False)
        )
        if launcher is None:
            return
        if not launcher.is_file():
            reporter.warning("tmux", "Beads companion: launcher not found in the configured or default checkout.")
            return

        repo = session.detect_repo_root() or Path.cwd()
        argv = ["node", str(launcher), "--pane", pane, "--repo", str(repo), "--session", name]
        if socket != tmux_binary.DEFAULT_SOCKET:
            argv += ["--socket", socket]
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except ValueError as exc:
        reporter.warning("tmux", f"Beads companion: {exc}")
        return
    except (OSError, RuntimeError, subprocess.SubprocessError):
        reporter.warning("tmux", "Beads companion: could not start the launcher or it timed out.")
        return

    companion = result.stdout.strip()
    if not result.returncode and _PANE_ID.fullmatch(companion):
        reporter.detail("tmux", f"Beads companion pane {companion}")
        return
    diagnostic = next((line.strip() for line in result.stderr.splitlines() if line.strip()), "")
    diagnostic = "".join(char for char in diagnostic if char.isprintable())[:300]
    if not diagnostic:
        diagnostic = f"launcher exited {result.returncode}." if result.returncode else "invalid pane id."
    reporter.warning("tmux", f"Beads companion: {diagnostic}")
