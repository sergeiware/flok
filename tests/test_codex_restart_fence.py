"""A Codex restart proof stays fenced to one process, thread, and pane."""

from contextlib import contextmanager

import pytest

from ai_cli import session_restart


@pytest.fixture
def target():
    return session_restart.CodexRestartIdentity("cx-example", "%42", "thread-1", "generation-1", 123, 9.0)


@pytest.fixture
def lock(monkeypatch):
    held = []

    @contextmanager
    def hold(name):
        held.append(name)
        try:
            yield lambda: None
        finally:
            held.pop()

    monkeypatch.setattr(session_restart, "session_lock", hold)
    return held


def test_idle_proof_is_rechecked_while_the_session_lock_is_held(target, lock):
    def read_identity():
        assert lock == [target.session]
        return target

    with session_restart.codex_restart_fence(target, read_identity, lambda _: "idle", lambda _: True) as recheck:
        assert lock == [target.session]
        recheck()
    assert not lock


@pytest.mark.parametrize(("status", "empty"), [("active", True), ("unknown", True), ("idle", False)])
def test_busy_unknown_or_draft_never_proves_idle(target, lock, status, empty):
    with pytest.raises(session_restart.Refusal):
        with session_restart.codex_restart_fence(target, lambda: target, lambda _: status, lambda _: empty):
            pytest.fail("unproved target entered the fence")


def test_target_replacement_during_proof_is_refused(target, lock):
    readings = iter([target, target, None])
    with session_restart.codex_restart_fence(
        target, lambda: next(readings), lambda _: "idle", lambda _: True
    ) as recheck:
        with pytest.raises(session_restart.Refusal, match="identity"):
            recheck()


def test_session_becoming_busy_before_action_is_refused(target, lock):
    states = iter(["idle", "active"])
    with session_restart.codex_restart_fence(target, lambda: target, lambda _: next(states), lambda _: True) as recheck:
        with pytest.raises(session_restart.Refusal, match="busy"):
            recheck()
