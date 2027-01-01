"""The launcher tells a configured registry which agent process runs each session.

``[session_register] start_command`` runs for every client when the launcher records the
agent process it started, and ``exit_command`` runs when the session is ended by hand.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from process_ownership import reap_tree, spawn_owned_python

from ai_cli import codex_session, session_register
from ai_cli import config as ai_config
from ai_cli import session_launch_state as launch_state
from ai_cli import session_registry as registry
from ai_cli import session_run_state as state
from ai_cli.internal_dispatch import handle_internal

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

NAME = "myproject-box-session-1"
TOOL = """\
import json, sys
log, mode = sys.argv[1], sys.argv[2]
with open(log, "a", encoding="utf-8") as out:
    out.write(json.dumps(sys.argv[3:]) + "\\n")
if mode == "fail":
    print("registry is down")
    sys.exit(3)
"""
START = ["up", "{name}", "--client", "{client}", "--pid", "{pid}", "--session-id={session_id}", "--pane={pane}"]
EXIT = ["retire", "{name}", "--client", "{client}"]


@pytest.fixture
def calls(tmp_path, monkeypatch):
    monkeypatch.delenv("TMUX_PANE", raising=False)
    tool = tmp_path / "tool.py"
    tool.write_text(TOOL, encoding="utf-8")
    log = tmp_path / "calls.jsonl"

    def configure(mode: str = "ok") -> None:
        lead = [sys.executable, str(tool), str(log), mode]
        config = ai_config._config_path()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            f"[session_register]\nstart_command = {json.dumps(lead + START)}\n"
            f"exit_command = {json.dumps(lead + EXIT)}\n",
            encoding="utf-8",
        )

    def read() -> list[list[str]]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    configure()
    read.configure = configure
    return read


@pytest.fixture
def agents():
    started = []

    def start(program: str):
        process = spawn_owned_python("import time; time.sleep(120)", program)
        started.append(process)
        return process

    yield start
    for process in started:
        reap_tree(process)


def _run(engine: str, tmp_path: Path, agent) -> tuple[str, str]:
    name = f"{engine}-{NAME}"
    launch_state.register_launch(
        name, new_start=True, engine=engine, cwd=tmp_path, project="myproject", options={}, extra_args=[]
    )
    generation = state.begin(name)
    state.mark_running(name, generation=generation)
    _internal("record-agent-identity", name, str(agent.pid), generation)
    return name, generation


def _internal(*argv: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        handle_internal(list(argv))
    assert stopped.value.code == 0


@pytest.mark.parametrize(("engine", "client"), [("c", "claude"), ("cx", "codex"), ("g", "agy"), ("p", "pi")])
def test_given_any_client_when_its_agent_is_recorded_then_start_command_names_session_and_process(
    tmp_path, monkeypatch, calls, agents, engine, client
):
    monkeypatch.setenv("TMUX_PANE", "%7")
    agent = agents(client)

    _run(engine, tmp_path, agent)

    assert calls() == [["up", NAME, "--client", client, "--pid", str(agent.pid), "--pane=%7"]]


def test_given_failing_start_command_when_agent_is_recorded_then_identity_is_still_recorded_with_one_warning(
    tmp_path, calls, agents, capsys
):
    calls.configure("fail")
    agent = agents("claude")

    name, _ = _run("c", tmp_path, agent)

    assert registry.load_registry()["sessions"][0]["agent_identity"]["pid"] == agent.pid
    assert len(calls()) == 1
    assert "exit 3): registry is down" in capsys.readouterr().err


@pytest.mark.parametrize(("cause", "retired"), [("manual_exit", True), ("unknown", False), ("host_reboot", False)])
def test_given_recorded_session_when_it_exits_then_only_a_manual_exit_runs_the_exit_command(
    tmp_path, monkeypatch, calls, agents, cause, retired
):
    monkeypatch.setattr(state, "_host_is_shutting_down", lambda: False)
    name, generation = _run("c", tmp_path, agents("claude"))

    assert state.mark_exited(name, cause, {}, generation=generation)

    assert calls()[1:] == ([["retire", NAME, "--client", "claude"]] if retired else [])


def test_given_another_running_session_with_the_name_when_one_exits_then_the_name_is_not_retired(
    tmp_path, monkeypatch, calls, agents
):
    monkeypatch.setattr(state, "_host_is_shutting_down", lambda: False)
    name, generation = _run("c", tmp_path, agents("claude"))
    _run("cx", tmp_path, agents("codex"))

    assert state.mark_exited(name, "manual_exit", {}, generation=generation)

    assert [call[0] for call in calls()] == ["up", "up"]


def test_given_recorded_session_when_an_exit_is_requested_then_the_exit_command_runs(tmp_path, calls, agents):
    name, generation = _run("c", tmp_path, agents("claude"))
    host = registry.load_registry()["sessions"][0]["owning_host"]

    state.request_manual_exit(name, host=host, generation=generation, targets={})

    assert calls()[1:] == [["retire", NAME, "--client", "claude"]]


def test_given_running_and_ended_agents_when_sessions_are_announced_then_only_the_running_one_is(
    tmp_path, calls, agents
):
    running, ended = agents("claude"), agents("codex")
    _run("c", tmp_path, running)
    _run("cx", tmp_path, ended)
    reap_tree(ended)
    before = len(calls())

    _internal("announce-sessions")

    assert calls()[before:] == [["up", NAME, "--client", "claude", "--pid", str(running.pid)]]


def test_given_codex_confirmation_when_the_thread_is_known_then_start_command_runs_again_with_its_id(
    tmp_path, monkeypatch, calls, agents
):
    agent = agents("codex")
    _run("cx", tmp_path, agent)
    monkeypatch.setattr(codex_session, "confirm", lambda *_args: None)
    monkeypatch.setenv(codex_session.SLOT_RECORD_ENV, str(tmp_path / "slot.codex.json"))
    monkeypatch.setenv(codex_session.LAUNCH_TOKEN_ENV, "token")
    monkeypatch.setenv("AI_SESSION_NAME", NAME)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "thread-1"})))

    assert codex_session.confirm_from_environment([]) == 0

    assert calls()[-1] == ["up", NAME, "--client", "codex", "--pid", str(agent.pid), "--session-id=thread-1"]


@pytest.mark.parametrize(
    "command",
    [
        ["codex", "resume", "--remote", "unix:///tmp/socket", "11111111-1111-4111-8111-111111111111"],
        ["codex", "resume", "11111111-1111-4111-8111-111111111111", "--no-alt-screen", "--search"],
        [
            "codex",
            "resume",
            "11111111-1111-4111-8111-111111111111",
            "--profile=review",
            "--enable",
            "example_feature",
        ],
        ["python", "-m", "ai_cli.codex_headless", "11111111-1111-4111-8111-111111111111"],
    ],
)
def test_resume_start_command_receives_thread_without_a_startup_hook(tmp_path, calls, agents, command):
    agent = agents("codex")
    name, generation = _run("cx", tmp_path, agent)
    assert state.record_agent(name, agent.pid, generation, cmdline=command) is None
    assert calls()[-1] == [
        "up",
        NAME,
        "--client",
        "codex",
        "--pid",
        str(agent.pid),
        "--session-id=11111111-1111-4111-8111-111111111111",
    ]


def test_ambiguous_resume_identity_is_not_announced(tmp_path, calls, agents):
    agent = agents("codex")
    name, generation = _run("cx", tmp_path, agent)
    command = ["codex", "resume", "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
    assert state.record_agent(name, agent.pid, generation, cmdline=command) is None
    assert calls()[-1] == ["up", NAME, "--client", "codex", "--pid", str(agent.pid)]


def test_resume_option_value_is_not_a_thread_id(tmp_path, calls, agents):
    agent = agents("codex")
    name, generation = _run("cx", tmp_path, agent)
    command = ["codex", "resume", "--model", "11111111-1111-4111-8111-111111111111"]
    assert state.record_agent(name, agent.pid, generation, cmdline=command) is None
    assert calls()[-1] == ["up", NAME, "--client", "codex", "--pid", str(agent.pid)]


@pytest.mark.parametrize(("args", "registered"), [([], ["codex"]), (["--headless"], [])])
def test_only_a_session_with_its_own_codex_process_registers_from_the_confirmation(
    args, registered, tmp_path, monkeypatch, calls, agents
):
    agent = agents("codex")
    _run("cx", tmp_path, agent)
    seen: list[str] = []
    monkeypatch.setattr(session_register, "register", seen.append)
    monkeypatch.setattr(codex_session, "confirm", lambda *_args: None)
    monkeypatch.setenv(codex_session.SLOT_RECORD_ENV, str(tmp_path / "slot.codex.json"))
    monkeypatch.setenv(codex_session.LAUNCH_TOKEN_ENV, "token")
    monkeypatch.setenv("AI_SESSION_NAME", NAME)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "thread-1"})))

    assert codex_session.confirm_from_environment(args) == 0

    assert seen == registered
    assert calls()[-1] == ["up", NAME, "--client", "codex", "--pid", str(agent.pid), "--session-id=thread-1"]


def test_an_unknown_confirmation_argument_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv(codex_session.SLOT_RECORD_ENV, str(tmp_path / "slot.codex.json"))
    monkeypatch.setenv(codex_session.LAUNCH_TOKEN_ENV, "token")
    assert codex_session.confirm_from_environment(["--other"]) == 1
