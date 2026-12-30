"""Launch a session that no terminal of this launch attaches to: on a remote host, or Codex without its UI."""

import shutil
import subprocess
from pathlib import Path

from .. import launch_reporter as _launch_reporter
from .. import output as _out
from .. import session_script as _session_script
from ..launch_reporter import LaunchReporter
from . import remote as _remote_launch


def run_remote(command: list[str], started: str, reporter: LaunchReporter) -> int:
    """Run a remote launch that attaches nothing here, and return its exit code.

    The session outlives this command, so nothing is recorded for this pane and nothing is marked ended.
    """
    if shutil.which(command[0]) is None:
        reporter.error("transport", _remote_launch._missing_ssh_message(command[0]))
        return 127
    code = _out.run_relayed(_out.Tag.LAUNCH, "remote", command, stdin=subprocess.DEVNULL).returncode
    if code:
        reporter.error("transport", f"the detached launch on the remote host exited {code}")
    else:
        reporter.phase("session").outcome(started)
    return code


def codex_headless(*, detached: bool, running: Path | None, replay_recipe: dict | None, tui_reason: str) -> bool:
    """Whether a Codex session's script runs it without the terminal UI.

    A new launch decides: detached is headless unless a reason for the terminal UI was given.
    A live session keeps what its script (``running``) does, and a replay what its recipe records.
    """
    if running is not None:
        try:
            return _session_script.CODEX_HEADLESS_CHECK in running.read_text(encoding="utf-8")
        except OSError:
            return False
    if replay_recipe is not None:
        return bool(replay_recipe["options"].get("codex_headless"))
    if detached and tui_reason:
        _launch_reporter.active().detail("session", f"Codex keeps its terminal UI: {tui_reason}")
    return detached and not tui_reason
