"""An AI session cannot start or rename a session with a descriptive slug the owner did not approve."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from conftest import run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from test_session_reload_loop import tmux_socket as tmux_socket

from ai_cli import config, launch_reporter, name_registry, output, session_naming
from ai_cli.session_launch import allocation, launch, reuse_gate, slug_gate
from ai_cli.session_launch.identity import _NamingRequest

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry", "host_alias")

read_launching_agent = slug_gate.launching_agent
read_parent_agent = slug_gate.parent_agent
FIRSTMATE = {"firstmate": {"session_name": "chief"}}


@pytest.fixture
def host_alias(monkeypatch):
    monkeypatch.setenv("AI_HOST", "test-host")
    aliases = config.get_xdg_config_home() / session_naming.ALIAS_FILENAME
    aliases.parent.mkdir(parents=True, exist_ok=True)
    aliases.write_text('[aliases]\ntest-host = "tst"\n', encoding="utf-8")


@pytest.fixture
def first_name():
    return sorted(name for name in name_registry.known_names(name_registry.discover().registry) if len(name) == 4)[0]


def _approver(tmp_path, code):
    script = tmp_path / "approve.py"
    script.write_text(
        "import sys\n"
        "assert sys.argv[1:] == ['--task', 'TASK-1', '--slug', 'docs-review']\n"
        f"print('no owner quote', file=sys.stderr)\nsys.exit({code})\n",
        encoding="utf-8",
    )
    return {"session_slug": {"approval_command": [sys.executable, str(script)]}}


def _launch(monkeypatch, name, *, caller="claude", approval="", settings=None, custom="", allow_name=False, **kwargs):
    monkeypatch.setattr(slug_gate, "launching_agent", lambda: caller)
    options = {"engine": "c", "firstmate": False, "remote": False, "dry_run": False, **kwargs}
    slug_gate.require_approval(
        name=name,
        naming=_NamingRequest(custom=custom or None, allow_name=allow_name),
        project_prefix="MYP",
        repo_alias="myp",
        config=settings or {},
        approval=approval,
        reporter=launch_reporter.active(),
        **options,
    )


def _refused(monkeypatch, capsys, name, **kwargs):
    with pytest.raises(SystemExit) as stop:
        _launch(monkeypatch, name, **kwargs)
    assert stop.value.code == 1
    return capsys.readouterr().err


def _approvals():
    log = config.get_xdg_state_home() / slug_gate.APPROVAL_LOG
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


@pytest.mark.parametrize("engine", ["c", "cx", "g", "p"])
def test_given_an_ai_session_when_it_launches_a_slug_then_the_refusal_shows_the_launch_without_it(
    monkeypatch, capsys, engine
):
    err = _refused(monkeypatch, capsys, "docs-review", engine=engine)

    assert "claude may not put the slug 'docs-review'" in err
    assert f"  ai {engine} -p myp\n" in err
    assert "myp-tst-<first name>" in err
    assert "--slug-approval <task id>" in err


@pytest.mark.parametrize("slug", ["docs-review", "docs-1", "docs-ada"])
def test_given_a_chosen_first_name_when_the_slug_is_refused_then_the_shown_launch_keeps_the_name(
    monkeypatch, capsys, slug
):
    assert "  ai c -p myp -N ada\n" in _refused(monkeypatch, capsys, slug, custom="ada")


@pytest.mark.parametrize("name", ["docs-review", "myp-tst-docs-review", "naming"])
def test_given_a_remote_launch_when_an_ai_session_adds_a_slug_then_it_is_refused(monkeypatch, capsys, name):
    assert "myp-<host>-<first name>" in _refused(monkeypatch, capsys, name, remote=True)


def test_given_a_person_when_they_launch_a_slug_then_it_continues(monkeypatch):
    _launch(monkeypatch, "docs-review", caller=None)


@pytest.mark.parametrize("name", ["", "3", "myp-tst-3"])
def test_given_an_ai_session_when_the_name_has_no_slug_then_it_continues(monkeypatch, name):
    _launch(monkeypatch, name)


def test_given_an_ai_session_when_the_name_is_a_first_name_then_it_continues(monkeypatch, first_name):
    _launch(monkeypatch, first_name)
    _launch(monkeypatch, f"myp-tst-{first_name}")


@pytest.mark.parametrize(
    ("name", "refused"), [("", 0), ("chief", 0), ("1", 0), ("docs-review", 1), ("docs-chief-1", 1)]
)
def test_given_a_firstmate_launch_when_the_name_adds_a_slug_then_only_that_is_refused(
    monkeypatch, capsys, name, refused
):
    monkeypatch.setattr(config, "load_config", lambda: FIRSTMATE)

    if refused:
        assert "  ai c -p myp -F\n" in _refused(monkeypatch, capsys, name, firstmate=True)
    else:
        _launch(monkeypatch, name, firstmate=True)


def test_given_a_task_that_quotes_the_owner_when_an_ai_session_launches_then_it_continues_and_is_recorded(
    monkeypatch, tmp_path
):
    before = len(_approvals())

    _launch(monkeypatch, "docs-review", approval="TASK-1", settings=_approver(tmp_path, 0))

    entries = _approvals()
    assert len(entries) == before + 1
    assert {key: entries[-1][key] for key in ("slug", "repo", "task", "launched_by")} == {
        "slug": "docs-review",
        "repo": "myp",
        "task": "TASK-1",
        "launched_by": "claude",
    }


def test_given_an_approved_dry_run_when_launching_then_nothing_is_recorded(monkeypatch, tmp_path):
    before = _approvals()

    _launch(monkeypatch, "docs-review", approval="TASK-1", settings=_approver(tmp_path, 0), dry_run=True)

    assert _approvals() == before


def test_given_a_task_the_check_rejects_when_launching_then_it_is_refused_with_the_reason(
    monkeypatch, capsys, tmp_path
):
    err = _refused(monkeypatch, capsys, "docs-review", approval="TASK-1", settings=_approver(tmp_path, 3))

    assert "TASK-1 does not approve this slug: no owner quote" in err


@pytest.mark.parametrize("command", [None, [], "approve", [1], ["no-such-approval-command"]])
def test_given_no_working_approval_check_when_a_task_is_named_then_it_is_still_refused(monkeypatch, capsys, command):
    settings = {"session_slug": {"approval_command": command}}

    assert "checked" in _refused(monkeypatch, capsys, "docs-review", approval="TASK-1", settings=settings)


class _Parent:
    def __init__(self, name, *cmdline):
        self._name, self._cmdline = name, list(cmdline)

    def name(self):
        return self._name

    def cmdline(self):
        if self._cmdline == [None]:
            raise slug_gate.psutil.AccessDenied(1)
        return self._cmdline


@pytest.mark.parametrize(
    ("parents", "terminal", "caller"),
    [
        ([_Parent("bash", "bash"), _Parent("claude", "claude")], True, "claude"),
        ([_Parent("node", "node", "/opt/bin/codex", "resume")], True, "codex"),
        ([_Parent("AGY.EXE", "C:/tools/agy.exe")], True, "agy"),
        ([_Parent("bash", "-bash"), _Parent("sshd", "sshd")], False, "a process without a terminal"),
        ([_Parent("bash", "-bash"), _Parent("sshd", "sshd")], True, None),
        ([_Parent("vim", "vim", "notes.md", "claude")], True, None),
        ([_Parent("node", "node", "/lib/node_modules/@anthropic-ai/claude-code/cli.js")], True, "claude"),
        ([_Parent("cmd.exe", "cmd.exe", "/c", "C:\\\\tools\\\\codex.cmd")], True, "codex"),
        (
            [_Parent("node", "node", "--no-warnings", "/lib/node_modules/@anthropic-ai/claude-code/cli.js")],
            True,
            "claude",
        ),
        ([_Parent("node", "node", "/ho" "me/me/report.js", "claude")], True, None),
        ([_Parent("bun", "bun", "run", "/opt/bin/codex.js")], True, "codex"),
        ([_Parent("node", "node", "--no-warnings", "/ho" "me/me/report.js", "claude")], True, None),
        ([_Parent("node", "node", "--require", "/opt/preload.js", "/opt/bin/codex.js")], True, "codex"),
        ([_Parent("pwsh", "pwsh", "-ExecutionPolicy", "Bypass", "-File", "C:\\tools\\codex.ps1")], True, "codex"),
        ([_Parent("bash", "bash", "-c", "cd ~/projects/claude-code/ && ai c docs-review")], True, None),
        ([_Parent("zsh", "-zsh"), _Parent("login", None), _Parent("launchd", None)], True, None),
        (
            [_Parent("node", "node", "/lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js")],
            True,
            "pi",
        ),
        ([_Parent("2.1.300", "/ho" "me/me/.local/share/claude/versions/2.1.300", "--resume")], True, "claude"),
        ([_Parent("2.1.300", "/ho" "me/me/tools/versions/2.1.300")], True, None),
    ],
    ids=[
        "claude",
        "codex-under-node",
        "agy-on-windows",
        "no-terminal",
        "person",
        "word-in-arguments",
        "package",
        "shim",
        "options-first",
        "script-argument",
        "subcommand",
        "flag-then-script",
        "option-value",
        "powershell-file",
        "shell-text",
        "hidden-root-process",
        "pi-package",
        "claude-version-file",
        "other-version-file",
    ],
)
def test_given_the_processes_above_a_launch_when_read_then_an_ai_client_or_a_missing_terminal_is_named(
    monkeypatch, parents, terminal, caller
):
    monkeypatch.setattr(slug_gate.psutil, "Process", lambda: type("P", (), {"parents": lambda _self: parents})())
    stdin = type("In", (), {"isatty": lambda _self: terminal, "fileno": lambda _self: 0})()
    monkeypatch.setattr(slug_gate.sys, "stdin", stdin)
    monkeypatch.setattr(output, "_is_console", lambda _stream: True)
    monkeypatch.setattr(slug_gate, "parent_agent", read_parent_agent)

    assert read_launching_agent() == caller


def test_given_unreadable_parents_when_launching_then_the_caller_is_not_taken_for_a_person(monkeypatch):
    def denied():
        raise psutil.AccessDenied(1)

    monkeypatch.setattr(slug_gate.psutil, "Process", denied)
    monkeypatch.setattr(slug_gate, "parent_agent", read_parent_agent)

    assert "cannot be read" in read_launching_agent()


def _rename(monkeypatch, old, new, caller="claude"):
    monkeypatch.setattr(slug_gate, "launching_agent", lambda: caller)
    monkeypatch.setattr(config, "load_config", lambda: FIRSTMATE)
    slug_gate.require_rename_approval(
        old=old, new=new, stem="myp-tst", config={}, approval="", dry_run=False, reporter=launch_reporter.active()
    )


def test_given_an_ai_session_when_it_renames_a_session_to_a_slug_then_it_is_refused(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _rename(monkeypatch, "myp-tst-ada", "myp-tst-docs-ada")

    err = capsys.readouterr().err
    assert "Nothing was renamed" in err
    assert "Keep the name myp-tst-ada." in err


@pytest.mark.parametrize(
    ("old", "new", "caller"),
    [
        ("myp-tst-docs-ada", "myp-tst-ada", "claude"),
        ("myp-tst-docs-1", "myp-tst-docs-2", "claude"),
        ("myp-tst-ada", "myp-tst-chief-ada", "claude"),
        ("myp-tst-ada", "myp-tst-docs-ada", None),
    ],
    ids=["slug-removed", "slug-kept", "firstmate", "person"],
)
def test_given_a_rename_that_adds_no_slug_or_a_person_when_renaming_then_it_continues(monkeypatch, old, new, caller):
    _rename(monkeypatch, old, new, caller)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows calls its null device a terminal")
def test_given_the_windows_null_device_when_asked_for_a_terminal_then_it_is_none(monkeypatch):
    with Path(os.devnull).open() as null:
        monkeypatch.setattr(sys, "stdin", null)
        assert null.isatty()
        assert not output.stdin_is_tty()


PROBE = """
import pty, sys, time
from pathlib import Path
ready, answer, *nested = sys.argv[1:]
if nested:
    sys.exit(pty.spawn([sys.executable, __file__, ready, answer]))
while not Path(ready).exists():
    time.sleep(0.05)
from ai_cli.session_launch import slug_gate
Path(answer + ".part").write_text(repr(slug_gate.launching_agent()))
Path(answer + ".part").rename(answer)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="a pane is matched by its POSIX terminal name")
@pytest.mark.real_tmux
@pytest.mark.parametrize(
    ("attached", "nested", "caller"),
    [(False, False, "a tmux pane nobody is attached to"), (True, False, None), (False, True, None)],
    ids=["detached", "attached", "terminal-inside-another-program"],
)
def test_given_a_tmux_pane_when_nobody_is_attached_to_it_then_it_does_not_count_as_a_person(
    tmux_socket, tmp_path, attached, nested, caller
):
    probe, ready, answer = tmp_path / "probe.py", tmp_path / "ready", tmp_path / "answer"
    probe.write_text(PROBE, encoding="utf-8")
    tmux = ["tmux", "-f", os.devnull, "-S", tmux_socket]
    pane = [sys.executable, str(probe), str(ready), str(answer), *(["nested"] if nested else [])]
    subprocess.run([*tmux, "new-session", "-d", "-s", "work", shlex.join(pane)], check=True)
    if attached:
        client = shlex.join(["env", "-u", "TMUX", *tmux, "attach-session", "-t", "=work"])
        subprocess.run([*tmux, "new-session", "-d", "-s", "viewer", client], check=True)
    deadline = time.monotonic() + 30
    clients = [*tmux, "list-clients", "-t", "=work"]
    while attached and not subprocess.check_output(clients) and time.monotonic() < deadline:
        time.sleep(0.05)
    ready.touch()
    while not answer.exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    assert answer.read_text() == repr(caller)


@pytest.mark.skipif(sys.platform == "win32", reason="a pane is matched by its POSIX terminal name")
@pytest.mark.parametrize(
    ("answer", "caller"),
    [
        ("no server running on /tmp/tmux-1000/default", None),
        ("error connecting to /tmp/tmux-1000/default (No such file or directory)", None),
        ("protocol version mismatch", "a tmux pane whose viewers cannot be read"),
    ],
    ids=["server-gone", "socket-gone", "other-error"],
)
def test_given_tmux_lists_no_panes_when_launching_then_only_a_server_that_is_gone_counts_as_no_pane(
    monkeypatch, answer, caller
):
    def failed(argv, **_options):
        raise subprocess.CalledProcessError(1, argv, stderr=answer)

    main, terminal = os.openpty()
    try:
        with os.fdopen(terminal) as stdin:
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(slug_gate, "parent_agent", lambda: None)
            monkeypatch.setattr(slug_gate.subprocess, "run", failed)
            monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
            assert read_launching_agent() == caller
    finally:
        os.close(main)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "myproject"
    commit = ["-c", "user.name=user", "-c", "user.email=user@example.com", "commit", "-q", "--allow-empty", "-m", "x"]
    for argv in (["git", "init", "-q", str(path)], ["git", "-C", str(path), *commit]):
        subprocess.run(argv, check=True)
    code, output = _ai(path, "register", "-p", str(path), "-x", "myp")
    assert code == 0, output
    return path


def _worktrees(repo):
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True
    )
    return listed.stdout.count("worktree ")


def _ai(repo, *args):
    launcher = Path(sys.executable).with_name("ai.exe" if sys.platform == "win32" else "ai")
    env = {key: value for key, value in os.environ.items() if key != "AI_CLI_SESSION_NAMES"}
    env["AI_CLI_SKIP_AUTO_UPDATE"] = "1"
    run = subprocess.run(
        [str(launcher), *args],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    return run.returncode, run.stdout + run.stderr


@pytest.mark.parametrize(
    "args",
    [("docs-review",), ("docsreview", "-N", "docsreview", "--allow-name")],
    ids=["new", "slug-as-name"],
)
def test_given_no_person_when_the_command_plans_a_slug_then_it_plans_no_session(repo, args):
    code, output = _ai(repo, "c", "-d", *args)

    assert code != 0, output
    assert _worktrees(repo) == 1
    assert "may not put the slug 'docs" in output


def test_given_the_remote_side_of_a_launch_when_a_slug_ends_in_an_unused_index_then_it_starts_nothing(repo):
    code, output = _ai(repo, "c", "review-alpha-1", "--is-remote", "-d")

    assert code == 2, output
    assert "no session holds index review-alpha-1" in output
    assert _worktrees(repo) == 1


def test_given_no_person_when_a_retitle_adds_a_slug_then_it_refuses(repo):
    code, output = _ai(repo, "adopt-session", "myp-tst-1", "-c", "retitle", "-T", "myp-tst-docs-1", "-n")

    assert code == 1, output
    assert "Nothing was renamed" in output


def test_given_an_unchecked_approval_when_a_retitle_names_it_then_the_refusal_says_why(repo):
    title = "myp-tst-docs-1"
    code, output = _ai(repo, "adopt-session", "myp-tst-1", "-c", "retitle", "-T", title, "-l", "TASK-1", "-n")

    assert code == 1, output
    assert "--slug-approval cannot be checked" in output


def test_given_no_person_when_the_command_renames_to_a_slug_then_it_refuses(repo):
    code, output = _ai(repo, "migrate-session", "myp-tst-1", "myp-tst-docs-1")

    assert code == 1, output
    assert "Nothing was renamed" in output
    assert "Keep the name myp-tst-1." in output


def test_given_an_ai_session_when_it_reserves_a_slugged_name_itself_then_it_is_refused(monkeypatch, capsys):
    monkeypatch.setattr(slug_gate, "parent_agent", lambda: "claude")

    with pytest.raises(SystemExit):
        allocation.require_approval("c", "docs-review", _NamingRequest(), "MYP", {}, firstmate=False)

    assert "may not put the slug 'docs-review'" in capsys.readouterr().err


def test_given_a_remote_launch_when_it_reserves_a_name_over_ssh_then_the_gate_leaves_it_to_the_first_host(monkeypatch):
    monkeypatch.setattr(slug_gate, "parent_agent", lambda: None)
    monkeypatch.setattr(slug_gate, "launching_agent", lambda: "a process without a terminal")

    allocation.require_approval("c", "docs-review", _NamingRequest(), "MYP", {}, firstmate=False)


@pytest.mark.parametrize(
    ("name", "custom", "slug"),
    [
        ("docs-review", "zephyrus", "docs-review-zephyrus"),
        ("docs-zephyrus", "zephyrus", "docs-zephyrus"),
        ("2", "zephyrus", "zephyrus"),
    ],
    ids=["both", "already-joined", "name-only"],
)
def test_given_a_new_first_name_when_an_ai_session_launches_then_the_whole_addition_needs_approval(
    monkeypatch, capsys, name, custom, slug
):
    err = _refused(monkeypatch, capsys, name, custom=custom, allow_name=True)

    assert f"the slug '{slug}'" in err
    assert "  ai c -p myp\n" in err


@pytest.mark.parametrize("agent", ["claude", None])
def test_given_the_remote_side_of_a_launch_when_an_ai_client_is_above_it_then_only_that_is_gated(monkeypatch, agent):
    asked = []
    monkeypatch.setattr(slug_gate, "parent_agent", lambda: agent)
    monkeypatch.setattr(slug_gate, "require_approval", lambda **given: asked.append(given["name"]) or sys.exit(9))
    monkeypatch.setattr(launch, "_enter_launch_directory", lambda **_given: sys.exit(0))

    code, _out, _err = run_cli(["ai", "c", "docs-review", "--is-remote", "-d"])

    assert asked == (["docs-review"] if agent else [])
    assert (code == 9) == bool(agent)


@pytest.mark.parametrize("recovery", [["--start-fresh"], ["-J", "11111111-1111-4111-8111-111111111111"]])
def test_given_an_antigravity_recovery_when_launched_then_its_name_is_still_checked_for_a_slug(monkeypatch, recovery):
    asked = []
    monkeypatch.setattr(launch, "_check_engine_prerequisites", lambda **_given: "")
    monkeypatch.setattr(slug_gate, "require_approval", lambda **given: asked.append(given["name"]) or sys.exit(9))
    monkeypatch.setattr(launch, "_enter_launch_directory", lambda **_given: sys.exit(0))

    code, _out, err = run_cli(["ai", "g", "docs-review", *recovery, "-d"])

    assert (code, asked) == (9, ["docs-review"]), err


@pytest.mark.parametrize("agent", ["claude", None])
def test_given_the_remote_side_of_a_launch_when_an_ai_client_is_above_it_then_reuse_is_checked_too(monkeypatch, agent):
    asked = []
    monkeypatch.setattr(slug_gate, "parent_agent", lambda: agent)
    monkeypatch.setattr(slug_gate, "require_approval", lambda **_given: None)
    monkeypatch.setattr(reuse_gate, "require_reuse", lambda **given: asked.append(given["name"]) or sys.exit(9))
    monkeypatch.setattr(launch, "_enter_launch_directory", lambda **_given: sys.exit(0))

    code, _out, err = run_cli(["ai", "c", "-N", "zoe", "--is-remote", "-d"])

    assert asked == (["zoe"] if agent else []), err
    assert (code == 9) == bool(agent)
