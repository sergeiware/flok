"""``ai delete-session`` removes an Antigravity conversation and prints how to put it back."""

from __future__ import annotations

import json
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner
from session_delete_world import TITLE, TOKEN, world

from ai_cli.main import _cli_group

__all__ = ["world"]

MINE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


def _delete(*args: str):
    return CliRunner().invoke(_cli_group, ["delete-session", TITLE, *args])


def _rows(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT * FROM conversation_summaries ORDER BY conversation_id").fetchall()


def _store(world, *, mine_workspaces: list[str]) -> dict:
    store = Path.home() / ".gemini" / "antigravity-cli"
    for sub in ("cache", "conversations", "brain"):
        (store / sub).mkdir(parents=True, exist_ok=True)
    elsewhere = (world["tmp"] / "elsewhere").resolve()
    db = store / "conversation_summaries.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, title TEXT, preview BLOB)"
        )
        for cid, uris in ((MINE, mine_workspaces), (OTHER, [elsewhere.as_uri()])):
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                (cid, json.dumps(uris), TITLE, b"\x00\x01"),
            )
    cache = store / "cache" / "last_conversations.json"
    cache.write_text(json.dumps({str(world["wt"].resolve()): MINE, str(elsewhere): OTHER}))
    data = store / "conversations" / f"{MINE}.db"
    data.write_bytes(b"conversation")
    (store / "brain" / MINE).mkdir()
    (store / "brain" / MINE / "note.md").write_text("kept in the archive")
    return {"db": db, "cache": cache, "data": data, "brain": store / "brain" / MINE}


@pytest.mark.parametrize("world", ["agy"], indirect=True)
@pytest.mark.usefixtures("registry_backend")
def test_given_an_antigravity_session_when_deleted_then_its_conversation_goes_and_the_restore_commands_bring_it_back(
    world,
):
    paths = _store(world, mine_workspaces=[world["wt"].resolve().as_uri()])
    rows_before, cache_before = _rows(paths["db"]), json.loads(paths["cache"].read_text())

    result = _delete("-y")

    assert result.exit_code == 0, result.output
    assert [row[0] for row in _rows(paths["db"])] == [OTHER]
    assert MINE not in paths["cache"].read_text()
    assert not paths["data"].exists()
    assert not paths["brain"].exists()
    assert TOKEN not in world["fleet"].rows()

    restores = [line.split("restore:", 1)[1].strip() for line in result.output.splitlines() if "restore:" in line]
    assert restores, result.output
    for command in restores:
        shell = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
        subprocess.run(shell if sys.platform == "win32" else shlex.split(command), check=True)
    assert _rows(paths["db"]) == rows_before
    assert json.loads(paths["cache"].read_text()) == cache_before
    assert paths["data"].read_bytes() == b"conversation"
    assert (paths["brain"] / "note.md").read_text() == "kept in the archive"


@pytest.mark.parametrize("world", ["agy"], indirect=True)
@pytest.mark.registry_backends("sqlite")
@pytest.mark.usefixtures("registry_backend")
def test_given_a_conversation_shared_with_another_workspace_when_deleted_then_nothing_of_it_is_removed(world):
    shared = [world["wt"].resolve().as_uri(), (world["tmp"] / "elsewhere").resolve().as_uri()]
    paths = _store(world, mine_workspaces=shared)
    rows_before = _rows(paths["db"])

    result = _delete("-y")

    assert result.exit_code == 2, result.output
    assert "transcript: refused" in result.output
    assert _rows(paths["db"]) == rows_before
    assert paths["data"].exists()
    assert paths["brain"].is_dir()
    assert TOKEN in world["fleet"].rows()
