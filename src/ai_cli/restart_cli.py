"""Click options and output for managed session restarts."""

import json

import click

from . import output
from .codex_session import EVENT_COMPLETION_OPTIONS
from .output import Tag, Untagged


def restart_options(func):
    for short, long, help_text in (
        ("-X", "--restart-session", "Restart one idle managed session; optional title, UUID or tmux name"),
        ("-Y", "--restart-check", "Check restart gates without acting; optional target"),
    ):
        func = click.option(short, long, is_flag=False, flag_value="", default=None, help=help_text)(func)
    func = click.option(
        "-G", "--restart-headless", is_flag=True, help="Move a Codex restart to the shared daemon (requires -X or -Y)"
    )(func)
    func = click.option(
        *EVENT_COMPLETION_OPTIONS,
        is_flag=True,
        help="Return a JSON launch receipt without waiting for replacement registration (requires -X)",
    )(func)
    return click.option("-j", "--json", "restart_json", is_flag=True, help="Print restart results as JSON")(func)


def show_restart_report(report: dict, *, json_output: bool) -> None:
    if json_output:
        output.raw(Untagged.JSON, json.dumps(report, sort_keys=True))
    else:
        output.emit(
            Tag.SESSION,
            "session",
            "restart; " + "; ".join(f"{key}={value}" for key, value in report.items() if key != "remedy"),
        )
        if report.get("remedy"):
            output.emit(Tag.SESSION, "session", report["remedy"])
