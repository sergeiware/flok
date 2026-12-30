"""The generated supervisor keeps Codex pinning separate from Claude."""

import subprocess

import posix_shell
import pytest

from ai_cli.session_script import get_engine_script


@pytest.mark.parametrize("engine", ["c", "cx"])
def test_generated_supervisor_parses_and_contains_client_specific_pins(engine, tmp_path):
    script = get_engine_script(engine, "example", f"{engine}-example", f"{engine}-", "example")
    script_path = tmp_path / "supervisor.sh"
    script_path.write_text(script, encoding="utf-8")
    assert (
        subprocess.run(
            [posix_shell.require_bash(), "-n", str(script_path)], capture_output=True, check=False, timeout=30
        ).returncode
        == 0
    )
    assert 'while [[ "$engine" == "c" && -e "$_restart_request" ]]' in script
    assert 'while [[ "$engine" == "cx" && -e "$_restart_request" ]]' in script
    assert '--expected-thread "$_codex_thread"' in script
    assert '--expected-version "$_codex_version"' in script
    assert '[[ -n "${_codex_thread:-}" && -n "${_codex_version:-}" ]] || exit 78' in script


def test_pinned_codex_launch_never_starts_the_namer():
    script = get_engine_script("cx", "example", "cx-example", "cx-", "example")
    assert 'if ! ${_restart_requested:-false} && [[ -z "$(ai internal resolve-codex-session' in script


def test_pinned_codex_launch_does_not_forward_a_prompt():
    script = get_engine_script("cx", "example", "cx-example", "cx-", "example")
    assert "elif ! ${_restart_requested:-false} && [[ $# -gt 0 ]]; then" in script
