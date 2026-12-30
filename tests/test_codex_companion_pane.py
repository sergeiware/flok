"""Drive the generated Codex launch body with a fake launcher and agent."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import posix_shell
import pytest
from process_ownership import owned_process

from ai_cli.session_script import get_engine_script

SESSION = "demo-box-iris"
DIAGNOSTIC = "The target pane refused the companion."

pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("node"), reason="requires POSIX and Node")


@pytest.fixture
def launch(tmp_path, monkeypatch, request):
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-cli-utils" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_HOST", "box")
    repo = tmp_path / "session repo"
    repo.mkdir()
    launcher = Path.home() / "projects" / getattr(request, "param", "magist") / "apps/terminal/bin/launch.mjs"
    launcher.parent.mkdir(parents=True)
    calls = tmp_path / "launcher.jsonl"
    log = tmp_path / "launch.log"
    log.touch()
    agent = tmp_path / "agent"
    launcher.write_text(
        'import {appendFileSync} from "node:fs";\n'
        f"appendFileSync({json.dumps(str(calls))}, JSON.stringify(process.argv.slice(2)) + '\\n');\n"
        "const mode = process.env.TEST_COMPANION_MODE;\n"
        f"if (mode === 'refusal') {{ console.error({json.dumps(DIAGNOSTIC)}); process.exit(2); }}\n"
        "console.log(mode === 'invalid' ? 'unexpected output' : '%17');\n"
    )

    def run(settings="", *, mode="success", pane="%4", socket="private-socket", headless=False):
        script = get_engine_script("cx", SESSION, f"cx-{SESSION}", "cx-demo-", "demo", codex_headless=headless)
        if mode == "missing":
            settings += f'\n[codex_companion]\nlauncher = "{tmp_path}/missing.mjs"\n'
        config.write_text('[machine]\nhost_id = "box"\nos_type = "linux"\n' + settings)
        start = script.index("      _run_codex() {")
        end = script.index("    # END CODEX THREAD", start)
        harness = f"""
first_run=true
ai_name={SESSION}
tmux_session=cx-{SESSION}
agent_direnv_initialized=true
_ai_launch_log={shlex.quote(str(log))}
export AI_SESSION_NAME={SESSION} TMUX=/tmp/tmux-1000/{socket},100,0 TMUX_PANE={shlex.quote(pane)}
export TEST_COMPANION_MODE={shlex.quote(mode)}
ai() {{
  case "$2" in
    resolve-codex-session) printf 'known-thread\\n' ;;
    bind-codex-pane) : ;;
    codex-headless-check) return 0 ;;
    *) {shlex.quote(sys.executable)} -m ai_cli.main "$@" ;;
  esac
}}
run_agent() {{ printf '%s\\n' "$*" > {shlex.quote(str(agent))}; }}
{script[start:end]}
_run_codex
wait
"""
        script_path = tmp_path / "launch.sh"
        script_path.write_text(harness)
        with owned_process(
            [posix_shell.require_bash(), str(script_path)],
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            _, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr
        assert "ai_cli.codex_session launch" in agent.read_text()
        return stderr

    return run, repo, launcher, calls, log, agent


@pytest.mark.parametrize("launch", ["magist", "beads-ui"], indirect=True)
def test_given_default_enabled_when_launcher_succeeds_then_records_pane_and_starts_session(launch):
    run, repo, _, calls, log, _ = launch

    stderr = run()

    assert json.loads(calls.read_text()) == [
        "--pane",
        "%4",
        "--repo",
        str(repo),
        "--session",
        SESSION,
        "--socket",
        "private-socket",
    ]
    assert "Beads companion pane %17" in log.read_text()
    assert "Warning:" not in stderr


@pytest.mark.parametrize("section", ["codex_companion", "codex_companion.hosts.box"])
def test_given_disabled_config_when_codex_starts_then_launcher_is_skipped(launch, section):
    run, _, _, calls, _, _ = launch

    stderr = run(f"\n[{section}]\nenabled = false\n")

    assert not calls.exists()
    assert "Beads companion" not in stderr


def test_given_launcher_refusal_when_codex_starts_then_one_warning_includes_the_diagnostic(launch):
    run, _, _, calls, _, _ = launch

    stderr = run(mode="refusal")

    assert len(calls.read_text().splitlines()) == 1
    assert [line.split("Warning: ")[1] for line in stderr.splitlines() if "Warning: " in line] == [
        f"Beads companion: {DIAGNOSTIC}"
    ]


def test_given_launcher_symlink_into_a_worktree_when_codex_starts_then_refuses_that_path(launch):
    run, _, launcher, calls, _, _ = launch
    worktree_launcher = launcher.parent / ".worktrees/feature/launch.mjs"
    worktree_launcher.parent.mkdir(parents=True)
    worktree_launcher.write_text(launcher.read_text())
    link = launcher.with_name("override.mjs")
    link.symlink_to(worktree_launcher)

    stderr = run(f'\n[codex_companion]\nlauncher = "{link}"\n')

    assert not calls.exists()
    assert stderr.count("Warning: Beads companion:") == 1
    assert "worktree" in stderr


@pytest.mark.parametrize("mode", ["missing", "invalid"])
def test_given_unusable_launcher_when_codex_starts_then_reports_one_warning(launch, mode):
    run, _, _, _, _, _ = launch

    stderr = run(mode=mode)

    assert stderr.count("Warning: Beads companion:") == 1


@pytest.mark.parametrize(("headless", "pane"), [(True, "%4"), (False, "")])
def test_given_no_terminal_composer_when_codex_starts_then_launcher_is_skipped(launch, headless, pane):
    run, _, _, calls, _, agent = launch

    stderr = run(headless=headless, pane=pane)

    assert not calls.exists()
    assert "Beads companion" not in stderr
    assert ("--headless" in agent.read_text()) is headless
