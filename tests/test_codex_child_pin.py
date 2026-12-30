"""A Codex restart receipt permits one verified exact-thread launch."""

import contextlib
import json
from types import SimpleNamespace

import pytest

from ai_cli import session_restart as restart

THREAD = "11111111-1111-4111-8111-111111111111"
REQUEST = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(restart.config, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "sessions" / "cx-example.sh"
    script.parent.mkdir()
    script.write_text("script", encoding="utf-8")
    _, _, path = restart.state_paths("cx-example")
    path.parent.mkdir()
    request = {
        "version": 2,
        "engine": "cx",
        "session": "cx-example",
        "thread": THREAD,
        "request_id": REQUEST,
        "status": "acting",
        "expires_at": 200.0,
        "owner_pid": 1,
        "owner_identity": {},
        "supervisor_pid": 7,
        "supervisor_identity": {},
        "pane": "%42",
        "generation": "gen",
        "script_digest": restart._digest(script),
        "cwd": str(tmp_path),
        "old_child_pid": 8,
        "old_child_identity": {},
        "old_agent_pid": 9,
        "old_agent_identity": {},
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    monkeypatch.setattr(restart.time, "time", lambda: 100.0)
    monkeypatch.setattr(restart, "_same", lambda *_: True)
    monkeypatch.setattr(restart, "_run", lambda _: "cx-example\t%42\t7\tgen")
    monkeypatch.setattr(restart, "_clear_proof", lambda *_: {})
    monkeypatch.setattr(restart.psutil, "Process", lambda _: SimpleNamespace(ppid=lambda: 7, create_time=lambda: 50.0))

    @contextlib.contextmanager
    def held(_session):
        raise restart.Refusal("locked")
        yield

    monkeypatch.setattr(restart, "session_lock", held)
    return request, path


def test_receipt_allows_only_one_launch(world):
    assert restart.codex_child_pin("cx-example") == (0, THREAD)
    assert restart.codex_child_pin("cx-example") == (1, "")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("thread", "bad"),
        ("engine", "c"),
        ("status", "failed"),
        ("expires_at", 99),
        ("pane", "%99"),
        ("generation", "changed"),
        ("cwd", "/missing"),
    ],
)
def test_invalid_request_is_fenced(world, field, value):
    request, path = world
    request[field] = value
    path.write_text(json.dumps(request), encoding="utf-8")
    assert restart.codex_child_pin("cx-example") == (1, "")


def test_old_process_not_proved_gone_is_fenced(world, monkeypatch):
    def refuse(_):
        raise restart.Refusal("identity")

    monkeypatch.setattr(restart, "_clear_proof", refuse)
    assert restart.codex_child_pin("cx-example") == (1, "")
