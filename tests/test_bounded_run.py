"""A timed-out command run through ``bounded_run`` leaves no git lock behind."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from process_ownership import reap, spawn_owned

from ai_cli import bounded_run

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="git removes its locks on a POSIX signal")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    _git(
        path, "-c", "user.name=user", "-c", "user.email=user@example.com", "commit", "-q", "--allow-empty", "-m", "base"
    )
    return path


def test_given_git_holding_a_ref_lock_when_its_bound_expires_then_the_kill_leaves_no_lock(repo: Path):
    head = _git(repo, "rev-parse", "HEAD")
    lock = repo / ".git" / "refs" / "remotes" / "origin" / "registry.lock"
    transaction = f"start\\nupdate refs/remotes/origin/registry {head}\\nprepare\\n"
    command = ["sh", "-c", f'{{ printf "{transaction}"; sleep 60; }} | git -C "{repo}" update-ref --stdin; :']

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        bounded_run.run(command, timeout=3)

    assert time.monotonic() - started < 15
    assert not lock.exists()
    assert not list((repo / ".git").rglob("*.lock"))


def test_given_a_caller_killed_during_a_slow_fetch_when_the_bound_expires_then_git_is_ended(repo: Path, tmp_path: Path):
    pid_file = tmp_path / "git.pid"
    caller = (
        "import subprocess, sys\n"
        "from ai_cli import bounded_run\n"
        "real = subprocess.Popen\n"
        "def recording(command, *args, **kwargs):\n"
        "    process = real(command, *args, **kwargs)\n"
        "    if command[0] == 'git':\n"
        f"        open({str(pid_file)!r}, 'w').write(str(process.pid))\n"
        "    return process\n"
        "subprocess.Popen = recording\n"
        f"bounded_run.run(['git', '-C', {str(repo)!r}, '-c', 'protocol.ext.allow=always', 'fetch',"
        " 'ext::sleep 60'], timeout=3, outlive_caller=True)\n"
    )
    source = Path(bounded_run.__file__).resolve().parent.parent
    parent = spawn_owned([sys.executable, "-c", caller], env={**os.environ, "PYTHONPATH": str(source)})
    try:
        deadline = time.monotonic() + 20
        while not (pid_file.exists() and pid_file.read_text()):
            assert parent.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        git = psutil.Process(int(pid_file.read_text()))
        time.sleep(1)
        parent.kill()
        parent.wait()
        assert git.is_running()
        git.wait(timeout=30)
    finally:
        reap(parent)
