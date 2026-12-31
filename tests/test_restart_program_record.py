"""An update or a policy edit leaves a running session restartable; a changed program does not."""

from __future__ import annotations

import re

import pytest
from test_session_restart import world as world

from ai_cli import claude_connectors, config, restart_programs
from ai_cli import session_restart as restart
from ai_cli.session_launch import engine_command

OLD_TOOLS = ["mcp__claude_ai_Slack__*", "mcp__claude_ai_Gmail__send"]


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    tools: list[str] = []
    monkeypatch.setattr(claude_connectors, "resolve_disallowed_tools", lambda *args, **kwargs: list(tools))
    return tools


def gate(world):
    return restart.managed_gate(world.record, config.read_restart_config(world.settings))


def assert_refused(world):
    with pytest.raises(restart.Refusal) as caught:
        gate(world)
    assert caught.value.reason == "supervisor-upgrade-required"


def forget_records(world):
    (world.script.parent.parent / "session-programs" / f"{world.session}.json").unlink()


def generate(world, **kwargs):
    return engine_command._engine_script_from_meta(world.meta, **kwargs)


def run_as(monkeypatch, running: str):
    """The shells hold ``running`` open while the stable file has the current program."""
    monkeypatch.setattr(restart, "_script_source", lambda pid, path: running)


def unguarded_exit_record(program: str) -> str:
    changed, count = re.subn(r"(?m)^( *)\( trap '' INT; (.*record_shell_agent_exit.*) \) \|\|$", r"\1\2 ||", program)
    assert count == 1
    return changed


def template_changes(monkeypatch):
    original = engine_command._engine_script_from_meta
    monkeypatch.setattr(
        engine_command,
        "_engine_script_from_meta",
        lambda *args, **kwargs: original(*args, **kwargs) + "\n: a later release\n",
    )


@pytest.mark.parametrize(
    ("running_tools", "current_tools", "old_exit_line"),
    [
        ([], [], True),
        ([], OLD_TOOLS, False),
        ([], OLD_TOOLS, True),
        (OLD_TOOLS, ["mcp__other"], False),
        (OLD_TOOLS, [], False),
        (["Plain_Tool"], OLD_TOOLS, False),
    ],
)
def test_given_an_unrecorded_older_program_when_gated_then_it_is_accepted(
    world, monkeypatch, policy, running_tools, current_tools, old_exit_line
):
    running = generate(world, disallowed_tools=running_tools)
    if old_exit_line:
        running = unguarded_exit_record(running)
    policy[:] = current_tools
    run_as(monkeypatch, running)
    forget_records(world)

    assert gate(world).session == world.session


@pytest.mark.parametrize("value", ["'$(id)'", "'a;id'", "'a' ; id", "''", "'mcp__a, b'", '"mcp__a"'])
def test_given_an_unrecorded_program_with_a_malformed_tool_list_when_gated_then_it_is_refused(
    world, monkeypatch, value
):
    running = generate(world, disallowed_tools=["mcp__a*"]).replace("'mcp__a*'", value)
    assert value in running
    run_as(monkeypatch, running)

    assert_refused(world)


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize(
    "tamper",
    [
        lambda program: program + "\nexit 0\n",
        lambda program: program.replace('--name "$ai_name"', '--name "$ai_name" --add-dir /', 1),
        lambda program: program.replace("first_run=true", "first_run=true; id", 1),
    ],
)
def test_given_a_tampered_program_when_gated_then_it_is_refused(world, monkeypatch, recorded, tamper):
    current = world.script.read_text(encoding="utf-8")
    running = tamper(current)
    assert running != current
    run_as(monkeypatch, running)
    if not recorded:
        forget_records(world)

    assert_refused(world)


def test_given_a_recorded_program_when_the_template_changes_then_it_is_accepted(world, monkeypatch):
    template_changes(monkeypatch)

    assert gate(world).session == world.session


def test_given_a_refreshed_script_when_the_older_program_still_runs_then_it_is_accepted(world, monkeypatch):
    running = world.script.read_text(encoding="utf-8")
    template_changes(monkeypatch)
    refreshed = engine_command._engine_script_from_meta(world.meta)
    assert engine_command._write_launch_script_if_changed(world.script, refreshed)
    run_as(monkeypatch, running)

    assert gate(world).source == refreshed


@pytest.mark.parametrize("template_changed", [True, False])
def test_given_a_record_for_another_restart_protocol_when_gated_then_it_is_refused(
    world, monkeypatch, template_changed
):
    if template_changed:
        template_changes(monkeypatch)
    monkeypatch.setattr(restart_programs, "RESTART_PROTOCOL", restart_programs.RESTART_PROTOCOL + 1)

    assert_refused(world)
