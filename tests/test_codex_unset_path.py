"""The fallback must preserve the executable search used when PATH is absent."""

import os
import shutil
import subprocess

import pytest

from ai_cli.session_launch.launch import _check_engine_prerequisites


@pytest.mark.skipif(os.name != "posix", reason="POSIX defines the default shell search path")
def test_given_unset_path_when_user_codex_is_found_then_default_tools_remain_available(tmp_path, monkeypatch):
    """This boundary owns PATH; a real child checks both shell and Codex lookup."""
    monkeypatch.delenv("PATH", raising=False)
    if shutil.which("codex"):
        pytest.skip("the system default PATH already has Codex")
    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    codex = user_bin / "codex"
    codex.write_text("#!/bin/sh\nexit 0\n")
    codex.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))

    _check_engine_prerequisites(
        agy_argv=[],
        agy_cmd="",
        configured_pi_provider=None,
        dry_run=False,
        engine="cx",
        extra_args=[],
        pi_model=None,
        remote=False,
        reporter=None,
    )

    result = subprocess.run(["sh", "-c", "command -v codex"], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == str(codex)


@pytest.mark.skipif(os.name != "posix", reason="POSIX treats an empty PATH entry as the working directory")
def test_given_empty_path_when_user_codex_is_found_then_child_keeps_working_directory_search(tmp_path, monkeypatch):
    import sys

    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    codex = user_bin / "codex"
    codex.write_text("#!/bin/sh\nexit 0\n")
    codex.chmod(0o755)
    tool = tmp_path / "local-tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "")

    _check_engine_prerequisites(
        agy_argv=[],
        agy_cmd="",
        configured_pi_provider=None,
        dry_run=False,
        engine="cx",
        extra_args=[],
        pi_model=None,
        remote=False,
        reporter=None,
    )
    child = subprocess.run(
        [sys.executable, "-c", "import shutil; assert shutil.which('local-tool'); assert shutil.which('codex')"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert child.returncode == 0, child.stderr
