"""The configured idle probe must answer for the exact current Codex target."""

import json
import subprocess
from contextlib import contextmanager
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from ai_cli import session_restart as restart


@pytest.fixture
def identity():
    return restart.CodexRestartIdentity("cx-example", "%42", "thread-1", "generation-1", 123, 9.0)


def answer(target, **overrides):
    return {
        "identity": asdict(target),
        "thread_state": "idle",
        "composer_state": "empty",
        "observed_at": 100.0,
        "publisher": {
            "id": "publisher-1",
            "thread": target.thread,
            "generation": target.generation,
            "writer_pid": target.pid,
            "alive": True,
            "lease_until": 110.0,
            "version": "1.2.3",
        },
    } | overrides


def run_probe(monkeypatch, identity, payload, *, returncode=0):
    monkeypatch.setattr(restart.time, "time", lambda: 101.0)

    def run(argv, **_kwargs):
        evidence = dict(payload)
        evidence["host"] = argv[argv.index("--host") + 1]
        evidence["nonce"] = argv[argv.index("--nonce") + 1]
        return SimpleNamespace(returncode=returncode, stdout=json.dumps(evidence))

    monkeypatch.setattr(
        restart.subprocess,
        "run",
        run,
    )
    return restart.codex_host_idle(["probe"], identity)


def test_matching_fresh_idle_and_empty_answer_is_accepted(monkeypatch, identity):
    assert run_probe(monkeypatch, identity, answer(identity)) is True


@pytest.mark.parametrize("wrong_field", ["host", "nonce"])
def test_wrong_host_or_replayed_nonce_is_refused(monkeypatch, identity, wrong_field):
    monkeypatch.setattr(restart.time, "time", lambda: 101.0)

    def probe(argv, **_kwargs):
        payload = answer(identity)
        payload["host"] = argv[argv.index("--host") + 1] if "--host" in argv else "original-host"
        payload["nonce"] = argv[argv.index("--nonce") + 1] if "--nonce" in argv else "original-nonce"
        payload[wrong_field] = "different"
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

    monkeypatch.setattr(restart.subprocess, "run", probe)
    assert restart.codex_host_idle(["probe"], identity) is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"thread_state": "active"},
        {"thread_state": "notLoaded"},
        {"thread_state": "unknown"},
        {"composer_state": "draft"},
        {"composer_state": "unknown"},
        {"observed_at": 90.0},
        {"observed_at": 102.0},
        {"observed_at": True},
        {"identity": {}},
        {"publisher": None},
        {"publisher": {"id": "publisher-1", "lease_until": 99.0}},
    ],
)
def test_unproved_or_wrong_answer_is_refused(monkeypatch, identity, overrides):
    assert run_probe(monkeypatch, identity, answer(identity, **overrides)) is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", ""),
        ("thread", "other"),
        ("generation", "other"),
        ("writer_pid", 124),
        ("alive", False),
        ("lease_until", 100.0),
        ("version", ""),
    ],
)
def test_unproved_publisher_is_refused(monkeypatch, identity, field, value):
    evidence = answer(identity)
    evidence["publisher"][field] = value
    assert run_probe(monkeypatch, identity, evidence) is False


def test_missing_or_timed_out_command_is_refused(monkeypatch, identity):
    assert restart.codex_host_idle([], identity) is False

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("probe", 3)

    monkeypatch.setattr(restart.subprocess, "run", timeout)
    assert restart.codex_host_idle(["probe"], identity) is False


def test_nonzero_exit_is_refused_even_when_output_says_idle(monkeypatch, identity):
    assert run_probe(monkeypatch, identity, answer(identity), returncode=1) is False


def test_host_proof_runs_before_and_inside_lock_and_at_final_recheck(monkeypatch, identity):
    held = []
    observations = []

    @contextmanager
    def hold(_name):
        held.append(True)
        try:
            yield lambda: None
        finally:
            held.pop()

    monkeypatch.setattr(restart, "session_lock", hold)
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _name: identity)
    monkeypatch.setattr(
        restart,
        "codex_host_evidence",
        lambda _command, _identity: (
            observations.append(bool(held)) or restart.CodexPublisherEvidence("publisher-1", "1.2.3")
        ),
    )
    with restart.codex_host_fence(identity, ["probe"]) as recheck:
        recheck()
    assert observations == [False, True, True]


def test_publisher_replacement_before_action_is_refused(monkeypatch, identity):
    @contextmanager
    def hold(_name):
        yield lambda: None

    readings = iter(
        [
            restart.CodexPublisherEvidence("publisher-1", "1.2.3"),
            restart.CodexPublisherEvidence("publisher-1", "1.2.3"),
            restart.CodexPublisherEvidence("publisher-2", "1.2.3"),
        ]
    )
    monkeypatch.setattr(restart, "session_lock", hold)
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _name: identity)
    monkeypatch.setattr(restart, "codex_host_evidence", lambda *_args: next(readings))
    with restart.codex_host_fence(identity, ["probe"]) as recheck:
        with pytest.raises(restart.Refusal):
            recheck()
