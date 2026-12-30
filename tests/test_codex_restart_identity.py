"""A restart target must still be the same live Codex thread and process."""

import json
from types import SimpleNamespace

import pytest

from ai_cli import codex_session, live_sessions, session_registry, session_restart

THREAD = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def world(tmp_path, monkeypatch):
    bindings = tmp_path / codex_session.BINDINGS_DIR
    bindings.mkdir()
    (bindings / f"{THREAD}.json").write_text(
        json.dumps({"thread_id": THREAD, "tmux_session": "cx-example", "pane_id": "%42"}), encoding="utf-8"
    )
    monkeypatch.setattr(codex_session, "codex_home", lambda: tmp_path)
    monkeypatch.setattr(
        live_sessions,
        "live_codex_sessions",
        lambda: [{"thread_id": THREAD, "registry_record_id": "registry-1"}],
    )
    row = {
        "id": "registry-1",
        "name": "cx-example",
        "kind": "local",
        "run_state": "running",
        "generation": "generation-1",
        "agent_identity": {"pid": 123, "started_at": 9.0, "generation": "generation-1"},
    }
    monkeypatch.setattr(session_registry, "load_registry", lambda: {"sessions": [row]})
    monkeypatch.setattr(session_restart.psutil, "Process", lambda _: SimpleNamespace(create_time=lambda: 9.0))
    return row


def test_snapshot_binds_census_to_pane_generation_and_process(world):
    identity = session_restart.codex_restart_identity("cx-example")
    assert identity == session_restart.CodexRestartIdentity("cx-example", "%42", THREAD, "generation-1", 123, 9.0)


@pytest.mark.parametrize("field", ["run_state", "generation", "agent_identity"])
def test_missing_or_changed_live_evidence_is_refused(world, field):
    world[field] = None
    with pytest.raises(session_restart.Refusal, match="identity"):
        session_restart.codex_restart_identity("cx-example")


def test_reused_process_id_is_refused(world, monkeypatch):
    monkeypatch.setattr(session_restart.psutil, "Process", lambda _: SimpleNamespace(create_time=lambda: 10.0))
    with pytest.raises(session_restart.Refusal, match="identity"):
        session_restart.codex_restart_identity("cx-example")
