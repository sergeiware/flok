"""The remote side of ``ai c -R`` keeps colour although its stderr is copied through a pipe."""

from __future__ import annotations

import os

import pytest
from conftest import run_cli

from ai_cli import output
from ai_cli.session_launch import launch as session_launch

ESCAPE = "\x1b["


@pytest.fixture
def remote_launch(monkeypatch):
    seen: dict[str, str | None] = {}
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(
        session_launch,
        "_do_session_launch",
        lambda **kwargs: seen.update(inherited=os.environ.get(output.FORWARDED_COLOR_ENV)),
    )
    return seen


def test_given_forwarded_colour_when_the_remote_launcher_runs_then_its_piped_lines_are_coloured(
    monkeypatch, remote_launch
):
    monkeypatch.setenv(output.FORWARDED_COLOR_ENV, "1")

    code, _, err = run_cli(["ai", "c", "--is-remote", "-d", "-D"])

    assert code == 0
    assert ESCAPE in err
    assert remote_launch == {"inherited": None}
    assert not output.wants_color()


def test_given_no_forwarded_colour_when_the_remote_launcher_runs_piped_then_its_lines_are_plain(remote_launch):
    code, _, err = run_cli(["ai", "c", "--is-remote", "-d", "-D"])

    assert code == 0
    assert ESCAPE not in err


def test_given_forwarded_colour_and_no_color_when_the_remote_launcher_runs_then_its_lines_are_plain(
    monkeypatch, remote_launch
):
    monkeypatch.setenv(output.FORWARDED_COLOR_ENV, "1")
    monkeypatch.setenv("NO_COLOR", "1")

    code, _, err = run_cli(["ai", "c", "--is-remote", "-d", "-D"])

    assert code == 0
    assert ESCAPE not in err


@pytest.mark.parametrize("coloured", [True, False])
def test_given_the_launching_terminal_when_the_remote_command_is_built_then_colour_follows_it(coloured):
    command = session_launch._forwarded_color_command(coloured, "ai c --is-remote")

    assert command == (f"{output.FORWARDED_COLOR_ENV}=1 ai c --is-remote" if coloured else "ai c --is-remote")
