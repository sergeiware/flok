"""A pinned Codex restart cannot fall back to a different resumable thread."""

from types import SimpleNamespace

import pytest

from ai_cli import codex_session

THREAD = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def confirmed_slot(tmp_path, monkeypatch):
    path = tmp_path / "slot.json"
    path.write_text("{}")
    doc = {
        "slot": "cx-example",
        "cwd": str(tmp_path.resolve()),
        "phase": "confirmed",
        "thread_id": THREAD,
        "result": "confirmed",
        "resumable": None,
        "in_flight": {},
    }
    writes = []
    monkeypatch.setattr(codex_session, "_read", lambda _path: doc.copy())
    monkeypatch.setattr(codex_session, "_check_writer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        codex_session,
        "_client",
        lambda: SimpleNamespace(probe_thread=lambda *_args: SimpleNamespace(state=codex_session.PRESENT)),
    )
    monkeypatch.setattr(codex_session, "_write", lambda *_args: writes.append(True))
    monkeypatch.setattr(codex_session, "_writer", lambda: {"pid": 123})
    return path, tmp_path, writes


def test_pinned_thread_must_match_before_slot_is_written(confirmed_slot):
    path, cwd, writes = confirmed_slot
    with pytest.raises(codex_session.IdentityError, match="pinned"):
        codex_session.prepare(
            path, cwd, "cx-example", fresh=False, route="local-tmux", client_version="1.2.3", expected_thread=OTHER
        )
    assert writes == []


def test_pinned_confirmed_thread_can_resume(confirmed_slot):
    path, cwd, writes = confirmed_slot
    target, *_ = codex_session.prepare(
        path, cwd, "cx-example", fresh=False, route="local-tmux", client_version="1.2.3", expected_thread=THREAD
    )
    assert target == THREAD
    assert writes == [True]


def test_pinned_restart_refuses_fallback_to_an_older_resumable_thread(confirmed_slot, monkeypatch):
    path, cwd, writes = confirmed_slot
    doc = {
        "slot": "cx-example",
        "cwd": str(cwd.resolve()),
        "phase": "confirmed",
        "thread_id": THREAD,
        "result": "live-only",
        "resumable": {"thread_id": OTHER},
        "in_flight": {},
    }
    monkeypatch.setattr(codex_session, "_read", lambda _path: doc.copy())
    monkeypatch.setattr(
        codex_session,
        "_client",
        lambda: SimpleNamespace(
            probe_thread=lambda _cwd, thread: SimpleNamespace(
                state=codex_session.PRESENT if thread == OTHER else "missing", reason="unavailable"
            )
        ),
    )
    with pytest.raises(codex_session.IdentityError, match="pinned"):
        codex_session.prepare(
            path, cwd, "cx-example", fresh=False, route="local-tmux", client_version="1.2.3", expected_thread=THREAD
        )
    assert writes == []


def test_launch_argument_passes_the_pin_to_prepare(confirmed_slot, monkeypatch):
    path, cwd, writes = confirmed_slot
    monkeypatch.setattr(
        codex_session.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="codex-cli 1.2.3\n"),
    )
    result = codex_session.main(
        ["prepare", str(path), str(cwd), "cx-example", "false", "local-tmux", "--expected-thread", OTHER]
    )
    assert result == 1
    assert writes == []


def test_version_pin_must_match_the_child_environment(confirmed_slot, monkeypatch):
    path, cwd, writes = confirmed_slot
    monkeypatch.setattr(
        codex_session.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="codex-cli 1.2.3\n"),
    )
    args = ["prepare", str(path), str(cwd), "cx-example", "false", "local-tmux", "--expected-thread", THREAD]
    assert codex_session.main([*args, "--expected-version", "2.0.0"]) == 1
    assert writes == []
    assert codex_session.main([*args, "--expected-version", "1.2.3"]) == 0
    assert writes == [True]
