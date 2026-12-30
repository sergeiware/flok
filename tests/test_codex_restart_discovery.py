"""Codex restart discovery does not relax the existing safety gates."""

from types import SimpleNamespace

import pytest

from ai_cli import live_sessions, session_registry, session_restart


def test_live_codex_target_is_identified_but_not_restarted(monkeypatch):
    monkeypatch.setattr(session_restart, "records", list)
    monkeypatch.setattr(session_restart, "_pane_attach_client", lambda _: None)
    monkeypatch.setattr(
        live_sessions,
        "live_codex_sessions",
        lambda: [{"thread_id": "thread-1", "registry_record_id": "record-1"}],
    )
    monkeypatch.setattr(
        session_registry,
        "load_registry",
        lambda: {"sessions": [{"id": "record-1", "kind": "local", "name": "cx-example"}]},
    )
    with pytest.raises(session_restart.Refusal) as failure:
        session_restart.resolve_target("example")
    assert failure.value.reason == "codex-restart-unavailable"
    assert "cx-example" in failure.value.detail


def test_ambiguous_codex_alias_never_selects_a_session(monkeypatch):
    monkeypatch.setattr(session_restart, "records", list)
    monkeypatch.setattr(session_restart, "_pane_attach_client", lambda _: None)
    monkeypatch.setattr(
        live_sessions,
        "live_codex_sessions",
        lambda: [
            {"thread_id": "thread-1", "registry_record_id": "record-1"},
            {"thread_id": "thread-2", "registry_record_id": "record-2"},
        ],
    )
    monkeypatch.setattr(
        session_registry,
        "load_registry",
        lambda: {
            "sessions": [
                {"id": "record-1", "kind": "local", "name": "cx-example"},
                {"id": "record-2", "kind": "local", "name": "cx-r-example"},
            ]
        },
    )
    with pytest.raises(session_restart.Refusal) as failure:
        session_restart.resolve_target("example")
    assert failure.value.reason == "target"
    assert "2 candidates" in failure.value.detail


def test_unavailable_census_does_not_claim_a_target(monkeypatch):
    monkeypatch.setattr(session_restart, "records", list)
    monkeypatch.setattr(session_restart, "_pane_attach_client", lambda _: None)
    monkeypatch.setattr(live_sessions, "live_codex_sessions", lambda: None)
    with pytest.raises(session_restart.Refusal) as failure:
        session_restart.resolve_target("example")
    assert failure.value.reason == "target"
    assert failure.value.detail == "0 candidates"


def test_claude_target_uses_existing_resolution_after_codex_probe(monkeypatch, tmp_path):
    record = {"name": "claude-example", "sessionId": "conversation", "tmux": "c-example:@1.%42", "pid": 123}
    path = tmp_path / "record.json"
    monkeypatch.setattr(session_restart, "records", lambda: [(path, record)])
    monkeypatch.setattr(session_restart, "probe_for", lambda: SimpleNamespace(has_ended=lambda _pid: False))

    monkeypatch.setattr(session_restart, "_codex_candidates", lambda _: [])
    assert session_restart.resolve_target("claude-example") == (path, record)


def test_live_claude_and_codex_same_name_are_ambiguous(monkeypatch, tmp_path):
    record = {"name": "cx-example", "sessionId": "conversation", "tmux": "cx-example:@1.%42", "pid": 123}
    monkeypatch.setattr(session_restart, "records", lambda: [(tmp_path / "record.json", record)])
    monkeypatch.setattr(session_restart, "probe_for", lambda: SimpleNamespace(has_ended=lambda _pid: False))
    monkeypatch.setattr(session_restart, "_codex_candidates", lambda _: ["cx-example"])
    with pytest.raises(session_restart.Refusal) as failure:
        session_restart.resolve_target("cx-example")
    assert failure.value.reason == "target"
