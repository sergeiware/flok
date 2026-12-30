"""The generated supervisor keeps Codex pinning separate from Claude."""

import subprocess

import posix_shell
import pytest

from ai_cli.session_script import get_engine_script


@pytest.mark.parametrize("engine", ["c", "cx"])
def test_generated_supervisor_parses_and_contains_client_specific_pins(engine):
    script = get_engine_script(engine, "example", f"{engine}-example", f"{engine}-", "example")
    assert (
        subprocess.run(
            [posix_shell.require_bash(), "-n"], input=script, text=True, capture_output=True, check=False
        ).returncode
        == 0
    )
    assert 'while [[ "$engine" == "c" && -e "$_restart_request" ]]' in script
    assert 'while [[ "$engine" == "cx" && -e "$_restart_request" ]]' in script
    assert '--expected-thread "$_codex_thread"' in script
    assert '[[ -n "${_codex_thread:-}" ]] || exit 78' in script
