from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import psutil
from process_ownership import reap, spawn_owned
from process_wait import scaled

from ai_cli import session_adopt, session_exit, session_naming
from ai_cli import session_registry as registry


def test_exit_session_without_supervisor_identity_exits_verified_agent(tmp_path, monkeypatch):
    reg_path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "registry_path", lambda: reg_path)
    monkeypatch.setattr(session_adopt, "live_sessions", list)
    monkeypatch.setattr(
        session_exit.state.config,
        "load_config",
        lambda **_k: {"machine": {"host_id": "host-1"}},
    )
    monkeypatch.setattr(
        session_naming,
        "machine_identity",
        lambda host: SimpleNamespace(matches=lambda other: other == host),
    )

    child = spawn_owned([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        proc = psutil.Process(child.pid)
        started_at = proc.create_time()
        gen = "gen-no-sup-1"
        doc = {
            "schema": 2,
            "machine": "host-1",
            "sessions": [
                {
                    "id": "sess-no-sup-1",
                    "name": "c-session-1",
                    "kind": "local",
                    "owning_host": "host-1",
                    "generation": gen,
                    "run_state": "running",
                    "agent_identity": {
                        "engine_binding": "exclusive",
                        "generation": gen,
                        "pid": child.pid,
                        "started_at": started_at,
                    },
                }
            ],
        }
        reg_path.write_text(json.dumps(doc), encoding="utf-8")

        row, targets, self_exit = session_exit.resolve_exit("c-session-1")
        assert row["name"] == "c-session-1"
        assert targets["supervisor"] is None
        assert targets["agent"]["pid"] == child.pid
        assert self_exit is False

        result = session_exit.exit_session(
            "c-session-1",
            host="host-1",
            generation=gen,
            agent=session_exit.ProcessIdentity(**targets["agent"]),
            timeout=2,
        )
        assert result.registry_committed is True
        assert result.complete is True
        child.wait(timeout=scaled(5))
    finally:
        reap(child)
