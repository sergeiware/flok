"""A restart target must still be the same live Codex thread and process."""

import asyncio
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


@pytest.mark.parametrize("change", ["none", "thread", "process", "writer", "unconfirmed"])
def test_headless_identity_needs_confirmed_slot_and_exact_live_driver(world, monkeypatch, change):
    monkeypatch.setattr(live_sessions, "live_codex_sessions", list)
    doc = {"slot": "cx-example", "phase": "confirmed", "thread_id": THREAD, "in_flight": {}}
    monkeypatch.setattr(codex_session, "_read", lambda _: doc)
    monkeypatch.setattr(codex_session, "_recorded_writer", lambda _: ({"backend": "test"}, 123, 7))
    monkeypatch.setattr(session_restart, "_same", lambda *_: change != "writer")
    command = ["python", "-m", "ai_cli.codex_headless", THREAD]
    if change == "thread":
        command[-1] = "other"
    if change == "unconfirmed":
        doc["phase"] = "unconfirmed"
    process = SimpleNamespace(
        create_time=lambda: 10.0 if change == "process" else 9.0,
        cmdline=lambda: command,
        is_running=lambda: True,
        status=lambda: "running",
    )
    monkeypatch.setattr(session_restart.psutil, "Process", lambda _: process)
    if change == "none":
        assert session_restart.codex_restart_identity("cx-example").thread == THREAD
    else:
        with pytest.raises(session_restart.Refusal, match="identity"):
            session_restart.codex_restart_identity("cx-example")


@pytest.mark.parametrize("change", ["none", "loaded", "writer", "slot", "driver", "pin", "daemon"])
def test_terminal_fallback_requires_exact_pin_absence_and_no_local_holder(monkeypatch, change):
    from ai_cli import codex_daemon, codex_local_holders

    restart = session_restart
    monkeypatch.setattr(restart.os, "getpid", lambda: 123)
    monkeypatch.setattr(restart.os, "getuid", lambda: 500, raising=False)
    monkeypatch.setattr(restart, "codex_pinned_launch_mode", lambda *_: change != "pin")
    monkeypatch.setattr(restart, "codex_slot_holders", lambda *_args, **_kwargs: {222} if change == "slot" else set())
    monkeypatch.setattr(codex_local_holders, "rollout_writers", lambda *_: {222} if change == "writer" else set())

    def process(pid):
        return SimpleNamespace(
            create_time=lambda: (11 if change == "driver" else 9) if pid == 123 else 7,
            uids=lambda: SimpleNamespace(real=501 if change == "daemon" else 500),
        )

    monkeypatch.setattr(restart.psutil, "Process", process)

    class Client:
        async def call(self, method, _params):
            assert method == "server/diagnostics"
            return {"process": {"id": 456}}

    async def absent(*_):
        return change != "loaded"

    monkeypatch.setattr(codex_daemon, "thread_absent_from_daemon", absent)
    result = asyncio.run(restart.codex_terminal_fallback_proved(Client(), "cx-example", THREAD, 123, 9))
    assert result is (change == "none")
