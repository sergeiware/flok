"""Tests for automatic cleanup of stale throwaway probe session-meta files."""

from __future__ import annotations

import json
import os
from pathlib import Path

from ai_cli.stale_session_reaper import (
    Pane,
    SessionCandidate,
    StaleSessionReaper,
    reap_stale_probe_meta_files,
)


def _write_meta(
    state_home: Path,
    slot: str,
    payload: dict[str, object],
    *,
    mtime: float,
) -> Path:
    path = state_home / f"session-meta-{slot}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def test_reap_stale_probe_meta_removes_ended_probes_and_preserves_live_recent_and_regular(
    tmp_path: Path,
) -> None:
    now = 1_800_000_000.0
    old_mtime = now - 300.0
    fresh_mtime = now - 10.0

    ended_flagged = _write_meta(
        tmp_path,
        "g-demo-box-throwaway-1",
        {"session": "g-demo-box-throwaway-1", "probe": True},
        mtime=old_mtime,
    )
    ended_named = _write_meta(
        tmp_path,
        "cx-demo-box-probe-check-1",
        {"session": "cx-demo-box-probe-check-1"},
        mtime=old_mtime,
    )
    ended_worktree = _write_meta(
        tmp_path,
        "c-demo-box-temp-1",
        {
            "session": "c-demo-box-temp-1",
            "worktree_dir": "/tmp/state/probe-worktrees/demo-1234/demo-box-temp-1",
        },
        mtime=old_mtime,
    )
    running_probe = _write_meta(
        tmp_path,
        "g-demo-box-probe-live-1",
        {"session": "g-demo-box-probe-live-1", "probe": True},
        mtime=old_mtime,
    )
    launching_probe = _write_meta(
        tmp_path,
        "g-demo-box-probe-starting-1",
        {"session": "g-demo-box-probe-starting-1", "probe": True},
        mtime=fresh_mtime,
    )
    regular_session = _write_meta(
        tmp_path,
        "c-demo-box-alex",
        {"session": "c-demo-box-alex", "probe": False},
        mtime=old_mtime,
    )
    transcript = tmp_path / "sessions" / "g-demo-box-probe-check-1.agy.json"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"conversation_id": "keep-me"}', encoding="utf-8")

    removed = reap_stale_probe_meta_files(
        tmp_path,
        live_sessions={"g-demo-box-probe-live-1"},
        now=now,
    )

    assert set(removed) == {ended_flagged, ended_named, ended_worktree}
    assert not ended_flagged.exists()
    assert not ended_named.exists()
    assert not ended_worktree.exists()
    assert running_probe.exists()
    assert launching_probe.exists()
    assert regular_session.exists()
    assert transcript.exists()


class _FakeTmux:
    def __init__(self, sessions: list[SessionCandidate]) -> None:
        self._sessions = sessions

    def sessions(self) -> list[SessionCandidate]:
        return list(self._sessions)

    def capture_fingerprint(self, _candidate: SessionCandidate) -> str | None:
        return None

    def fence_and_kill(self, _session_id: str, _fingerprint: str) -> bool:
        return False


def test_stale_session_reaper_evaluate_once_cleans_ended_probe_meta_only_when_not_observe(
    tmp_path: Path,
) -> None:
    stale_probe = _write_meta(
        tmp_path,
        "cx-demo-box-probe-ended-1",
        {"session": "cx-demo-box-probe-ended-1", "probe": True},
        mtime=1_000.0,
    )
    live_probe = _write_meta(
        tmp_path,
        "cx-demo-box-probe-alive-1",
        {"session": "cx-demo-box-probe-alive-1", "probe": True},
        mtime=1_000.0,
    )
    live_candidate = SessionCandidate(
        session_id="$1",
        session_name="cx-demo-box-probe-alive-1",
        generation_token="tok-1",
        panes=(Pane(pane_id="%1", pid=12345),),
    )

    observe_reaper = StaleSessionReaper(
        config={"stale_session_reaper": {"mode": "observe", "stale_after_seconds": 3600}},
        state_home=tmp_path,
        tmux=_FakeTmux([live_candidate]),
    )
    observe_reaper.evaluate_once()
    assert stale_probe.exists()
    assert live_probe.exists()

    reap_reaper = StaleSessionReaper(
        config={"stale_session_reaper": {"mode": "reap", "stale_after_seconds": 3600}},
        state_home=tmp_path,
        tmux=_FakeTmux([live_candidate]),
    )
    reap_reaper.evaluate_once()
    assert not stale_probe.exists()
    assert live_probe.exists()
