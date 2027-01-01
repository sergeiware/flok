"""Frontend acceptance cases through the public commands and a fake T3 process."""

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from launch_naming import FIRST_NAME, record_stopped_session
from name_fleet import FLOW_BACKEND, HOST, STEM, build_fleet

from ai_cli import config, host_fence, session_model, session_registry
from ai_cli.main import _cli_group

pytestmark = [FLOW_BACKEND, pytest.mark.usefixtures("registry_backend")]

FAKE_T3 = """\
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
root = Path(__file__).parent
index = 0
while True:
    try:
        with (root / f'call-{index:08d}.json').open('x') as handle:
            json.dump(args, handle)
        break
    except FileExistsError:
        index += 1
mode = os.environ.get('TEST_T3_MODE', '')
if mode == 'unreadable' or (mode == 'refused' and args[:2] == ['thread', 'start']):
    print('Provider unavailable: ' + 'details ' * 100, file=sys.stderr)
    sys.exit(3)
if args[:2] == ['thread', 'show']:
    stored = json.loads((root / 'threads.json').read_text())
    row = next(row for row in stored if row['threadId'] == args[2])
    if mode == 'folder-unreadable':
        sys.exit(3)
    print(json.dumps(dict(thread=dict(row, worktreePath=row.get('worktreePath')))))
    sys.exit(0)
project = args[args.index('--project') + 1] if '--project' in args else args[2]
known = root / 'known.json'
projects = json.loads(known.read_text()) if known.exists() else []
if args[:2] == ['project', 'add']:
    if mode == 'add-failed':
        print('Project access denied', file=sys.stderr)
        sys.exit(1)
    projects.append(project)
    known.write_text(json.dumps(projects))
    print('Project added')
    sys.exit(0)
if mode in ('unknown', 'add-failed') and project not in projects:
    print(f"No T3 Code project matches '{project}'. Pass a project id or a path inside a project.", file=sys.stderr)
    sys.exit(1)
threads = root / 'threads.json'
rows = json.loads(threads.read_text()) if threads.exists() else []
if args[:2] == ['thread', 'list']:
    if mode == 'parallel':
        (root / ('ready-' + Path(project).name)).touch()
        deadline = time.monotonic() + 5
        while len(list(root.glob('ready-*'))) < 2:
            if time.monotonic() >= deadline:
                sys.exit(5)
            time.sleep(0.01)
    listed = [{k: v for k, v in row.items() if k != 'worktreePath'} for row in rows if row.get('project') == project]
    print(json.dumps(listed))
elif args[:2] == ['thread', 'start']:
    message = sys.stdin.read() if args[3] == '-' else args[3]
    if args[3].startswith('-') and args[3] != '-':
        sys.exit(2)
    (root / 'message').write_text(message)
    title = args[args.index('--title') + 1]
    rows.append(dict(threadId='thread-1', title=title, project=project, status='idle', settledAt=None, archivedAt=None))
    threads.write_text(json.dumps(rows))
    print('unclear' if mode == 'unclear' else json.dumps(dict(threadId='thread-1', runId='run-1')))
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    fleet = build_fleet(tmp_path, monkeypatch)
    monkeypatch.chdir(fleet.repo)
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    monkeypatch.setenv("AI_CLI_SKIP_AUTO_UPDATE", "1")
    cfg = {
        "machine": {"host_id": HOST, "os_type": "linux"},
        "project": {"projects_dir": str(fleet.projects)},
        "project_registry": {str(fleet.repo): {"prefix": "myrepo"}},
        "codex": {"frontend": "t3"},
        "claude": {"frontend": "t3"},
        "worktree": {"enabled": False},
    }
    monkeypatch.setattr(config, "load_config", lambda **kwargs: cfg)
    monkeypatch.setattr("ai_cli.session_naming.resolve_or_prompt_host_alias", lambda **kwargs: "box")
    monkeypatch.setattr("ai_cli.session_naming.resolve_host_alias", lambda **kwargs: "box")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    monkeypatch.setattr("ai_cli.output.stdin_is_tty", lambda: True)
    for target in (
        "ai_cli.session_cli.install.trigger_background_update",
        "ai_cli.tunnel._ensure_nats_tunnel",
        "ai_cli.session_launch.terminal._preflight_direnv",
    ):
        monkeypatch.setattr(target, MagicMock())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "fake_t3.py"
    script.write_text(FAKE_T3)
    binary = bin_dir / ("t3.cmd" if os.name == "nt" else "t3")
    binary.write_text(f'@"{sys.executable}" "{script}" %*\n' if os.name == "nt" else f"#!{sys.executable}\n" + FAKE_T3)
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    return SimpleNamespace(cfg=cfg, fleet=fleet, bin=bin_dir, binary=binary)


def launch(engine="cx", *args):
    return CliRunner().invoke(_cli_group, [engine, "-N", FIRST_NAME, "-D", *args])


def calls(world, operation="start"):
    return [
        args
        for path in sorted(world.bin.glob("call-*.json"))
        if (args := json.loads(path.read_text()))[:2] == ["thread", operation] or operation is None
    ]


@pytest.mark.parametrize(
    ("engine", "provider", "effort"), [("cx", "codex", "reasoningEffort"), ("c", "claude-code", "effort")]
)
def test_given_t3_when_launching_then_one_thread_has_resolved_settings(world, engine, provider, effort):
    extra = ["--effort", "high"] if engine == "c" else ["-c", 'model_reasoning_effort="high"']
    result = launch(engine, "task", "--model", "test-model", *extra, "Build a small app")
    assert result.exit_code == 0, result.output + repr(result.exception)
    starts = calls(world)
    assert starts == [
        [
            "thread",
            "start",
            str(world.fleet.repo),
            "Build a small app",
            "--title",
            f"{STEM}-task-{FIRST_NAME}",
            "--provider",
            provider,
            "--model",
            "test-model",
            "--option",
            f"{effort}=high",
            "--json",
        ]
    ]
    assert "thread-1" in result.output and "open T3 Code" in result.output
    records = session_registry.load_registry()["sessions"]
    assert len(records) == 1
    assert records[0]["frontend"] == "t3"
    assert records[0]["t3_thread_id"] == "thread-1"
    assert records[0]["t3_project"] == str(world.fleet.repo)
    assert records[0]["relaunch"] == "never"
    assert not session_registry.load_registry().get("launch_reservations")


def test_given_no_prompt_when_launching_then_agent_waits(world):
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert calls(world)[0][3] == "Wait for the user to provide instructions."


@pytest.mark.parametrize("engine", ["cx", "c"])
def test_given_model_policy_when_launching_without_engine_args_then_defaults_are_used(world, monkeypatch, engine):
    policy = session_model.policy_path()
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "codex": {"family": "test-model", "effort": "high"},
                "claude": {"model": "test-model", "effort": "high"},
            }
        )
    )
    codex_home = world.bin / "codex-home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(json.dumps({"models": [{"slug": "test-model"}]}))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    result = launch(engine)
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert calls(world)[0][3] == "Wait for the user to provide instructions."
    assert calls(world)[0][5] == f"{STEM}-{FIRST_NAME}"
    assert calls(world)[0][-5:] == [
        "--model",
        "test-model",
        "--option",
        "reasoningEffort=high" if engine == "cx" else "effort=high",
        "--json",
    ]


@pytest.mark.parametrize("flag", ["--terminal", "-e", "--bare", "-b"])
def test_given_terminal_override_when_planning_then_default_route_is_preserved(world, flag):
    forced = launch("c", "task", flag, "-b", "-d")
    world.cfg["claude"].pop("frontend")
    default = launch("c", "task", "-b", "-d")
    assert forced.exit_code == default.exit_code == 0, forced.output + repr(forced.exception)
    assert "dry run -- nothing was created" in forced.output
    assert "bare" in forced.output and "T3 thread" not in forced.output
    assert calls(world, "list") == []


@pytest.mark.parametrize("options", [["-B"], ["-r"], ["-R"], ["--is-remote"], ["-o"]])
def test_given_terminal_only_mode_when_planning_then_t3_is_never_called(world, options):
    configured = launch("c", "task", "-b", "-d", *options)
    world.cfg["claude"].pop("frontend")
    default = launch("c", "task", "-b", "-d", *options)
    assert configured.exit_code == default.exit_code
    assert type(configured.exception) is type(default.exception)
    assert calls(world, "list") == []


def test_given_live_terminal_session_when_t3_is_unreadable_then_terminal_session_wins(world, monkeypatch):
    monkeypatch.setenv("TEST_T3_MODE", "unreadable")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", lambda: [f"cx-{STEM}-{FIRST_NAME}"])
    attach = MagicMock(side_effect=SystemExit(0))
    monkeypatch.setattr("ai_cli.session_launch.terminal._attach_for_launch", attach)
    monkeypatch.setattr("ai_cli.iterm2._configure_tmux_for_iterm2", MagicMock())
    monkeypatch.setattr("ai_cli.iterm2._rename_tmux_window", MagicMock())
    monkeypatch.setattr("ai_cli.session_launch.claude_resume._resume_suspended_panes", MagicMock())
    result = launch("cx")
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert attach.call_args.args == (f"cx-{STEM}-{FIRST_NAME}",)
    assert calls(world, "list") == []


def test_given_worktree_when_launching_then_t3_owns_worktree_creation(world):
    world.cfg["worktree"]["enabled"] = True
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert calls(world)[0][-5:] == ["--worktree", "HEAD", "--branch", f"{STEM}-task-{FIRST_NAME}", "--json"]
    assert not (world.fleet.repo / ".worktrees").exists()


@pytest.mark.parametrize("mode", ["refused", "unclear", "unreadable"])
def test_given_t3_failure_when_launching_then_reason_names_terminal_without_retry(world, monkeypatch, mode):
    monkeypatch.setenv("TEST_T3_MODE", mode)
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code != 0
    assert "--terminal" in result.output
    assert len(calls(world)) == (0 if mode == "unreadable" else 1)
    if mode == "unclear":
        assert "unclear" in result.output and f"{STEM}-task-{FIRST_NAME}" in result.output
        again = launch("cx", "task", "--model", "test-model")
        assert again.exit_code == 0, again.output + repr(again.exception)
        assert len(calls(world)) == 1
    if mode == "refused":
        assert "Provider unavailable:" in result.output
        assert "details " * 40 not in result.output


def test_given_missing_program_when_launching_then_terminal_is_named(world, monkeypatch):
    import shutil

    which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name, *args, **kwargs: None if name == "t3" else which(name, *args, **kwargs)
    )
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code != 0 and "not found" in result.output and "--terminal" in result.output
    assert calls(world) == []


def test_given_refused_admission_when_launching_then_no_thread_starts(world, monkeypatch):
    host_fence.take("test-request")
    monkeypatch.setenv("AI_CLI_LAUNCH_REASON", "restart")
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code != 0, result.output
    assert "fence" in result.output
    assert calls(world) == []


def test_given_existing_thread_when_launching_again_then_existing_thread_is_printed(world):
    first = launch("cx", "task", "--model", "test-model")
    second = launch("cx", "task", "--model", "test-model")
    assert first.exit_code == second.exit_code == 0, second.output + repr(second.exception)
    assert len(calls(world)) == 1
    assert "thread-1" in second.output


def test_given_unsupported_argument_when_launching_then_refuses_without_start(world):
    result = launch("cx", "task", "--model", "test-model", "--add-dir", "elsewhere")
    assert result.exit_code != 0
    assert "--add-dir" in result.output and "--terminal" in result.output
    assert calls(world) == []


def test_given_no_resolved_model_when_launching_then_terminal_escape_is_reported(world):
    result = launch()
    assert result.exit_code != 0
    assert "resolved model" in result.output and "--terminal" in result.output
    assert calls(world) == []


@pytest.mark.parametrize(
    "command",
    [["locate-session", f"{STEM}-task-{FIRST_NAME}"], ["sessions", "list", "-S", "host"], ["sessions", "list", "-j"]],
)
def test_given_t3_thread_when_reading_sessions_then_title_and_frontend_are_shown(world, command):
    started = launch("cx", "task", "--model", "test-model")
    assert started.exit_code == 0, started.output
    result = CliRunner().invoke(_cli_group, command)
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert f"{STEM}-task-{FIRST_NAME}" in result.output
    assert "T3" in result.output or '"frontend": "t3"' in result.output


@pytest.mark.parametrize(
    "command",
    [["locate-session", f"{STEM}-task-{FIRST_NAME}"], ["sessions", "list", "-S", "host"], ["sessions", "list", "-j"]],
)
def test_given_unreadable_t3_when_reading_sessions_then_other_results_survive(world, monkeypatch, command):
    started = launch("cx", "task", "--model", "test-model")
    assert started.exit_code == 0, started.output
    record_stopped_session("c-myproject-1")
    monkeypatch.setenv("TEST_T3_MODE", "unreadable")
    result = CliRunner().invoke(_cli_group, command)
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert "T3 cannot be read" in result.output
    if command[0] == "sessions":
        assert "c-myproject-1" in result.output
        if "-j" in command:
            assert json.loads(result.stdout)[0]["name"] == "c-myproject-1"
    else:
        assert f"{STEM}-task-{FIRST_NAME}" in result.output


def test_given_invalid_frontend_when_launching_then_configuration_is_refused(world):
    world.cfg["codex"]["frontend"] = "unknown"
    result = launch()
    assert result.exit_code != 0
    assert "codex.frontend must be terminal or t3" in result.output
    assert calls(world) == []


@pytest.mark.parametrize("engine", ["g", "p"])
def test_given_unsupported_engine_when_configured_for_t3_then_setting_is_refused(world, engine):
    world.cfg["agy" if engine == "g" else "pi"] = {"frontend": "t3"}
    result = launch(engine)
    assert result.exit_code != 0 and "supports only" in result.output and "--terminal" in result.output
    assert calls(world) == []


@pytest.mark.parametrize(
    "command", [["locate-session", "missing-session"], ["sessions", "list", "-j"], ["sessions", "list", "-S", "host"]]
)
def test_given_unknown_project_when_reading_then_no_t3_note_is_printed(world, monkeypatch, command):
    monkeypatch.setenv("TEST_T3_MODE", "unknown")
    result = CliRunner().invoke(_cli_group, command)
    assert result.exit_code == (1 if command[0] == "locate-session" else 0), result.output + repr(result.exception)
    assert "T3 cannot be read" not in result.output
    assert "No T3 Code project" not in result.output
    assert calls(world, "list")
    assert not (world.bin / "known.json").exists()


def test_given_unknown_project_when_launching_then_project_is_added_before_start(world, monkeypatch):
    monkeypatch.setenv("TEST_T3_MODE", "unknown")
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code == 0, result.output + repr(result.exception)
    operations = calls(world, None)
    add = ["project", "add", str(world.fleet.repo)]
    assert operations.count(add) == 1
    assert operations.index(add) < operations.index(calls(world)[0])
    assert "No T3 Code project" not in result.output


def test_given_failing_project_add_when_launching_then_reason_and_terminal_are_printed(world, monkeypatch):
    monkeypatch.setenv("TEST_T3_MODE", "add-failed")
    result = launch("cx", "task", "--model", "test-model")
    assert result.exit_code != 0
    assert "Project access denied" in result.output and "--terminal" in result.output
    assert calls(world) == []


@pytest.mark.parametrize("message", ["--help with this", "-"])
def test_given_dash_message_when_launching_then_t3_receives_message(world, message):
    result = launch("cx", "task", "--", "--model", "test-model", "--", message)
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert (world.bin / "message").read_text() == message


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("command", [["locate-session", f"{STEM}-task-{FIRST_NAME}"], ["sessions", "list", "-j"]])
def test_given_launched_project_when_unregistered_then_threads_remain_discoverable(world, monkeypatch, command, reuse):
    first = launch("cx", "task", "--model", "test-model")
    assert first.exit_code == 0, first.output
    state = config.get_xdg_state_home() / "t3-projects.json"
    if reuse:
        state.write_text("[]")
        again = launch("cx", "task", "--model", "test-model")
        assert again.exit_code == 0, again.output
        assert len(calls(world)) == 1
    before = state.stat()
    again = launch("cx", "task", "--model", "test-model")
    assert again.exit_code == 0, again.output
    after = state.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    world.cfg["project_registry"] = {}
    elsewhere = world.fleet.projects / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    result = CliRunner().invoke(_cli_group, command)
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert f"{STEM}-task-{FIRST_NAME}" in result.output
    assert {args[args.index("--project") + 1] for args in calls(world, "list")} >= {
        str(world.fleet.repo),
        str(elsewhere),
    }


def test_given_two_projects_when_listing_then_both_are_queried_together(world, monkeypatch):
    monkeypatch.setenv("TEST_T3_MODE", "parallel")
    second = world.fleet.projects / "myapp"
    second.mkdir()
    monkeypatch.chdir(second)
    (world.bin / "threads.json").write_text(
        json.dumps(
            [
                {"threadId": "one", "title": "session-1", "project": str(world.fleet.repo)},
                {"threadId": "two", "title": "session-2", "project": str(second)},
            ]
        )
    )
    result = CliRunner().invoke(_cli_group, ["sessions", "list", "-j"])
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert {row["name"] for row in json.loads(result.stdout)} == {"session-1", "session-2"}


def test_given_case_normalization_when_listing_then_project_spelling_is_preserved_once(world, monkeypatch):
    project = world.fleet.projects / "MyApp"
    project.mkdir()
    world.cfg["project_registry"][str(project)] = {"prefix": "myapp"}
    state = config.get_xdg_state_home() / "t3-projects.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps([str(project)]))
    monkeypatch.chdir(project)
    monkeypatch.setattr(os.path, "normcase", lambda path: str(path).lower())
    (world.bin / "threads.json").write_text(
        json.dumps([{"threadId": "one", "title": "session-1", "project": str(project)}])
    )

    result = CliRunner().invoke(_cli_group, ["sessions", "list", "-j"])

    assert result.exit_code == 0, result.output + repr(result.exception)
    assert [row["name"] for row in json.loads(result.stdout)] == ["session-1"]
    queried = [args[args.index("--project") + 1] for args in calls(world, "list")]
    assert sorted(queried) == sorted([str(world.fleet.repo), str(project)])


@pytest.mark.parametrize("registry", [[], {".": {}}, {".": {"prefix": "invalid prefix"}}])
def test_given_invalid_registry_when_discovering_then_validation_error_is_preserved(world, registry):
    """Protect discovery's validation contract before it submits any project queries."""
    from ai_cli import t3

    world.cfg["project_registry"] = registry
    with pytest.raises(config.ProjectPrefixError):
        t3.discover(world.cfg)
    assert calls(world, "list") == []


def test_given_concurrent_project_updates_when_listing_then_both_projects_are_retained(world, monkeypatch):
    """Exercise the persistence invariant directly because Click runners share process state."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import portalocker

    from ai_cli import t3

    state = config.get_xdg_state_home() / "t3-projects.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    second = world.fleet.projects / "myapp"
    second.mkdir()
    barrier = threading.Barrier(3, timeout=5)

    def remember(project):
        barrier.wait()
        t3.remember(project)

    with ThreadPoolExecutor(max_workers=2) as workers:
        with portalocker.Lock(str(state.with_suffix(".lock")), mode="a", timeout=5):
            pending = [workers.submit(remember, project) for project in (world.fleet.repo, second)]
            barrier.wait()
            for future in pending:
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.1)
            assert not state.exists()
        for future in pending:
            future.result(timeout=5)
    assert set(json.loads(state.read_text())) == {str(world.fleet.repo), str(second)}
    world.cfg["project_registry"] = {}
    elsewhere = world.fleet.projects / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    (world.bin / "threads.json").write_text(
        json.dumps(
            [
                {"threadId": "one", "title": "session-1", "project": str(world.fleet.repo)},
                {"threadId": "two", "title": "session-2", "project": str(second)},
            ]
        )
    )
    result = CliRunner().invoke(_cli_group, ["sessions", "list", "-j"])
    assert result.exit_code == 0, result.output + repr(result.exception)
    assert {row["name"] for row in json.loads(result.stdout)} == {"session-1", "session-2"}
