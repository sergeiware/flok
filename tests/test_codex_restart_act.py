"""A Codex restart is fenced, single-action, and verified separately."""

import contextlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from ai_cli import session_registry
from ai_cli import session_restart as restart
from ai_cli.process_probe import ProcessIdentity

_REAL_INSTALLED_VERSION = restart.codex_installed_version


def test_restart_headless_flag_reaches_the_restart_action(monkeypatch):
    from ai_cli.main import _cli_group

    seen = []

    def action(target, **options):
        seen.append((target, options))
        return restart._report("ready")

    monkeypatch.setattr(restart, "restart", action)
    result = CliRunner().invoke(_cli_group, ["--restart-headless", "-Y", "cx-example"])
    assert result.exit_code == 0, result.output
    assert seen == [("cx-example", {"check": True, "event_completion": False, "to_headless": True})]


def test_headless_option_without_restart_is_rejected():
    from ai_cli.main import _cli_group

    result = CliRunner().invoke(_cli_group, ["--restart-headless"])
    assert result.exit_code == 2
    assert "requires --restart-session or --restart-check" in result.output


@pytest.fixture
def world(tmp_path, monkeypatch):
    from ai_cli import codex_session
    from ai_cli.session_clients import PRESENT

    identity = restart.CodexRestartIdentity("cx-example", "%42", "thread", "gen", 123, 9.0)
    birth = ProcessIdentity("test", 1)
    script = tmp_path / "supervisor.sh"
    script.write_text("supervisor", encoding="utf-8")
    managed = restart.Managed("cx-example", "%42", "gen", 789, birth, 456, birth, birth, script, "supervisor", {})
    publisher = restart.CodexPublisherEvidence("publisher-old", "1.0.0")
    sent = []
    monkeypatch.setattr(restart.sys, "platform", "linux")
    monkeypatch.setattr(restart.config, "get_xdg_state_home", lambda: tmp_path)
    monkeypatch.setattr(restart, "_signal_supported", lambda: True)
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: identity)
    monkeypatch.setattr(restart, "codex_managed_gate", lambda *_: managed)
    monkeypatch.setattr(restart.session_run_state, "codex_headless_preference", lambda *_: False)
    monkeypatch.setattr(restart, "codex_installed_version", lambda _: "2.0.0")
    monkeypatch.setattr(restart, "codex_relaunch_gate", lambda _: None)
    monkeypatch.setattr(restart, "codex_local_holder_gate", lambda _: [])
    monkeypatch.setattr(
        codex_session, "_client", lambda: SimpleNamespace(probe_thread=lambda *_: SimpleNamespace(state=PRESENT))
    )
    monkeypatch.setattr(restart, "codex_host_evidence", lambda *_: publisher)
    monkeypatch.setattr(restart, "codex_shared_proof_capable", lambda _: True)
    monkeypatch.setattr(restart, "_identity", lambda _: birth)
    monkeypatch.setattr(restart.psutil, "Process", lambda _: SimpleNamespace(cwd=lambda: str(tmp_path)))
    monkeypatch.setattr(restart.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(restart.os, "pidfd_open", lambda *_: 72, raising=False)
    monkeypatch.setattr(restart, "_close_pidfd", lambda _fd: None)
    monkeypatch.setattr(
        restart.signal, "pidfd_send_signal", lambda _fd, sig: restart.os.kill(identity.pid, sig), raising=False
    )

    @contextlib.contextmanager
    def fence(*_):
        yield lambda: None

    monkeypatch.setattr(restart, "codex_host_fence", fence)
    settings = {"cooldown_seconds": 0, "request_lifetime_floor_seconds": 30, "relaunch_timeout_seconds": 1}
    return identity, settings, sent


def test_good_path_records_verified_restart_and_signals_once(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted", local="VERIFIED"))
    report = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})
    assert report["reason"] == "restarted"
    assert len(sent) == 1 and sent[0][0] == identity.pid
    request = json.loads(restart.state_paths(identity.session)[2].read_text(encoding="utf-8"))
    assert request["status"] == "retired" and request["thread"] == identity.thread


def test_headless_restart_refuses_an_unproved_local_holder(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(restart, "codex_headless_preflight", lambda _: None)
    monkeypatch.setattr(
        restart, "codex_local_holder_gate", lambda _: (_ for _ in ()).throw(restart.Refusal("holder-unverified"))
    )
    assert (
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]}, to_headless=True)["reason"]
        == "holder-unverified"
    )
    assert not sent


def test_local_holder_gate_refuses_a_writer_outside_the_old_process_tree(monkeypatch):
    from ai_cli import codex_local_holders

    identity = restart.CodexRestartIdentity("cx-example", "%42", "thread", "gen", 123, 9.0)
    agent = SimpleNamespace(create_time=lambda: 9.0, children=lambda **_: [SimpleNamespace(pid=124)])
    monkeypatch.setattr(restart.psutil, "Process", lambda _: agent)
    monkeypatch.setattr(restart, "_identity", lambda _: ProcessIdentity("test", 1))
    monkeypatch.setattr(restart, "codex_slot_holders", lambda *_args, **_kwargs: set())
    monkeypatch.setattr(codex_local_holders, "rollout_writers", lambda *_: {123, 124, 125})
    with pytest.raises(restart.Refusal, match="holder-unverified"):
        restart.codex_local_holder_gate(identity)
    monkeypatch.setattr(codex_local_holders, "rollout_writers", lambda *_: {123, 124})
    assert restart.codex_local_holder_gate(identity) == [{"pid": 124, "identity": {"backend": "test", "marker": 1}}]


def test_live_slot_holder_is_detected_and_unknown_birth_refuses(tmp_path, monkeypatch):
    from ai_cli import codex_session

    monkeypatch.setattr(restart.config, "get_xdg_state_home", lambda: tmp_path)
    directory = tmp_path / "sessions"
    directory.mkdir()
    (directory / "other.codex.json").touch()
    monkeypatch.setattr(
        codex_session,
        "_read",
        lambda _: {"thread_id": "thread", "in_flight": {"writer": {"backend": "test"}}},
    )
    monkeypatch.setattr(codex_session, "_recorded_writer", lambda _: ({"backend": "test"}, 124, 7))
    monkeypatch.setattr(
        restart,
        "probe_for",
        lambda: SimpleNamespace(is_present=lambda _: True, capture_identity=lambda _: ProcessIdentity("test", 7)),
    )
    assert restart.codex_slot_holders("thread") == {124}
    assert restart.codex_slot_holders("thread", exclude={124}) == set()
    monkeypatch.setattr(
        restart, "probe_for", lambda: SimpleNamespace(is_present=lambda _: True, capture_identity=lambda _: None)
    )
    with pytest.raises(restart.Refusal, match="holder-unverified"):
        restart.codex_slot_holders("thread")


@pytest.mark.parametrize("check", [False, True])
def test_migration_refuses_idle_only_adapter_before_writing_or_signalling(world, monkeypatch, check):
    identity, settings, sent = world
    monkeypatch.setattr(restart, "codex_headless_preflight", lambda _: None)
    monkeypatch.setattr(restart, "codex_shared_proof_capable", lambda _: False)
    result = restart.restart_codex(
        identity.session, settings, {"codex_idle": ["adapter"]}, check=check, to_headless=True
    )
    assert result["reason"] == "shared-proof-unavailable"
    assert not sent
    assert not restart.state_paths(identity.session)[2].exists()


def test_migration_refuses_before_signal_when_headless_is_unavailable(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(
        restart, "codex_headless_preflight", lambda _: (_ for _ in ()).throw(restart.Refusal("headless-unavailable"))
    )
    result = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]}, to_headless=True)
    assert result["reason"] == "headless-unavailable"
    assert not sent


def test_migration_records_the_requested_mode_with_the_exact_thread(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(restart, "codex_headless_preflight", lambda _: None)
    monkeypatch.setattr(restart, "persist_verified_codex_headless", lambda *_: True)
    observed = []

    def verify(*_args, **kwargs):
        request = json.loads(restart.state_paths(identity.session)[2].read_text(encoding="utf-8"))
        observed.append((request["thread"], request["codex_headless"], kwargs.get("require_shared")))
        return restart._report("restarted", local="VERIFIED")

    monkeypatch.setattr(restart, "verify_codex_replacement", verify)
    result = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]}, to_headless=True)
    assert result["reason"] == "restarted"
    assert observed == [(identity.thread, True, True)]
    assert len(sent) == 1


def test_successful_restart_retires_launch_authorization(world, monkeypatch):
    identity, settings, _ = world
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted", local="VERIFIED"))
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"
    _, result_path, request_path = restart.state_paths(identity.session)
    assert json.loads(result_path.read_text())["reason"] == "restarted"
    assert json.loads(request_path.read_text())["status"] == "retired"
    assert restart.resolve_child_pin(identity.session, "cx") == (3, "")


def test_failed_verification_fences_a_second_attempt(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("verification-failed"))
    assert (
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"]
        == "verification-failed"
    )
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restart-fenced"
    assert len(sent) == 1


def test_unreadable_rollout_refuses_before_signal(world, monkeypatch):
    from ai_cli import codex_session

    identity, settings, sent = world
    monkeypatch.setattr(
        codex_session, "_client", lambda: SimpleNamespace(probe_thread=lambda *_: SimpleNamespace(state="missing"))
    )
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted"))
    result = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})
    assert result["reason"] != "restarted"
    assert not sent


def test_idle_proof_is_last_check_before_signal(world, monkeypatch):
    identity, settings, _ = world
    events = []
    publisher = restart.CodexPublisherEvidence("publisher-old", "1.0.0")
    monkeypatch.setattr(restart, "codex_host_evidence", lambda *_: events.append("idle") or publisher)
    monkeypatch.setattr(restart, "codex_rollout_gate", lambda *_: events.append("rollout"))
    monkeypatch.setattr(restart, "_record_codex_signal", lambda *_: events.append("journal"))
    monkeypatch.setattr(restart.os, "kill", lambda *_: events.append("signal"))
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted"))
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"
    assert events[events.index("signal") - 1] == "idle"


def test_linux_signal_uses_process_bound_handle(world, monkeypatch):
    identity, settings, _ = world
    events = []
    monkeypatch.setattr(restart.sys, "platform", "linux")
    monkeypatch.setattr(restart.os, "pidfd_open", lambda pid, flags: events.append(("open", pid)) or 72, raising=False)
    monkeypatch.setattr(restart, "_close_pidfd", lambda fd: events.append(("close", fd)))
    monkeypatch.setattr(
        restart.signal, "pidfd_send_signal", lambda fd, sig: events.append(("signal", fd)), raising=False
    )
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted"))
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"
    assert ("open", identity.pid) in events
    assert ("signal", 72) in events
    assert ("close", 72) in events


def test_macos_refuses_changed_process_start_before_signal(world, monkeypatch, tmp_path):
    identity, settings, sent = world
    monkeypatch.setattr(restart.sys, "platform", "darwin")
    monkeypatch.setattr(
        restart.psutil, "Process", lambda _: SimpleNamespace(cwd=lambda: str(tmp_path), create_time=lambda: 10.0)
    )
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "identity"
    assert sent == []


@pytest.mark.parametrize("refusal", ["publisher", "managed", "adapter"])
def test_unproved_initial_evidence_never_signals(world, monkeypatch, refusal):
    identity, settings, sent = world
    if refusal == "publisher":
        monkeypatch.setattr(restart, "codex_host_evidence", lambda *_: None)
    elif refusal == "managed":

        def reject(*_):
            raise restart.Refusal("identity")

        monkeypatch.setattr(restart, "codex_managed_gate", reject)
    else:

        @contextlib.contextmanager
        def reject(*_):
            raise restart.Refusal("busy")
            yield

        monkeypatch.setattr(restart, "codex_host_fence", reject)
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] != "restarted"
    assert sent == []


def test_final_guard_refusal_never_signals(world, monkeypatch):
    identity, settings, sent = world

    @contextlib.contextmanager
    def fence(*_):
        def reject():
            raise restart.Refusal("busy")

        yield reject

    monkeypatch.setattr(restart, "codex_host_fence", fence)
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "busy"
    assert sent == []


def test_check_refuses_a_previously_failed_attempt(world):
    identity, settings, _ = world
    _, _, request = restart.state_paths(identity.session)
    request.parent.mkdir(parents=True)
    request.write_text(json.dumps({"status": "failed"}), encoding="utf-8")
    assert (
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]}, check=True)["reason"]
        == "restart-fenced"
    )


@pytest.mark.parametrize("failure", ["never", "disabled", "ambiguous", "recipe"])
def test_relaunch_policy_uncertainty_is_refused(monkeypatch, failure):
    row = {"kind": "local", "name": "cx-example", "relaunch": "auto"}
    rows = [row]
    monkeypatch.setattr(restart.session_run_state, "can_begin", lambda _: None)
    monkeypatch.setattr(session_registry, "load_registry", lambda: {"sessions": rows})
    monkeypatch.setattr(restart.config, "auto_restart_enabled", lambda _: failure != "disabled")
    if failure == "never":
        row["relaunch"] = "never"
    elif failure == "ambiguous":
        rows.append(row.copy())
    elif failure == "recipe":

        def refuse(_):
            raise ValueError("unavailable")

        monkeypatch.setattr(restart.session_run_state, "can_begin", refuse)
    with pytest.raises(restart.Refusal, match="no-boot-recipe"):
        restart.codex_relaunch_gate("cx-example")


def test_verification_requires_new_publisher_and_supervisor_ownership(world, monkeypatch, tmp_path):
    old, _, _ = world
    new = replace(old, pid=124, started_at=10.0)
    birth = ProcessIdentity("test", 1)
    managed = restart.Managed(old.session, old.pane, old.generation, 789, birth, 456, birth, birth, tmp_path, "", {})
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: new)
    monkeypatch.setattr(restart, "codex_host_evidence", lambda *_: restart.CodexPublisherEvidence("new", "2.0.0"))
    monkeypatch.setattr(restart, "_same", lambda *_: True)
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda _: SimpleNamespace(
            parents=lambda: [SimpleNamespace(pid=789)],
            is_running=lambda: True,
            status=lambda: "running",
            create_time=lambda: new.started_at,
        ),
    )
    original = restart.CodexPublisherEvidence("old", "1.0.0")
    assert restart.verify_codex_replacement(old, original, managed, "2.0.0", ["adapter"], 0)["reason"] == "restarted"
    monkeypatch.setattr(restart.psutil, "Process", lambda _: SimpleNamespace(parents=list))
    assert (
        restart.verify_codex_replacement(old, original, managed, "2.0.0", ["adapter"], 0)["reason"]
        == "verification-failed"
    )


def test_restart_routes_codex_without_changing_claude_check(world, monkeypatch, tmp_path):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "_codex_candidates", lambda _: [identity.session])
    monkeypatch.setattr(restart, "restart_codex", lambda *_, **__: {"reason": "codex-check"})

    def codex_target(_):
        raise restart.Refusal("codex-restart-unavailable")

    monkeypatch.setattr(restart, "resolve_target", codex_target)
    assert restart.restart(identity.session, check=True)["reason"] == "codex-check"

    claude = {"name": "claude"}
    monkeypatch.setattr(restart, "resolve_target", lambda _: (tmp_path, claude))
    monkeypatch.setattr(restart, "_pane", lambda _: ("c-example", "%88"))
    monkeypatch.setattr(restart, "_check", lambda record, *_: {"reason": record["name"]})
    assert restart.restart("c-example", check=True)["reason"] == "claude"


def test_detached_codex_helper_receives_exact_identity(world, monkeypatch):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "_codex_candidates", lambda _: [identity.session])
    monkeypatch.setattr(
        restart, "resolve_target", lambda _: (_ for _ in ()).throw(restart.Refusal("codex-restart-unavailable"))
    )
    monkeypatch.setenv("TMUX_PANE", identity.pane)
    spawned = []
    monkeypatch.setattr(restart.subprocess, "Popen", lambda argv, **_: spawned.append(argv))
    assert restart.restart(identity.session)["reason"] == "detached"
    assert json.loads(spawned[0][-1]) == restart.asdict(identity)


def test_detached_helper_carries_headless_intent(world, monkeypatch):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "_codex_candidates", lambda _: [identity.session])
    monkeypatch.setattr(
        restart, "resolve_target", lambda _: (_ for _ in ()).throw(restart.Refusal("codex-restart-unavailable"))
    )
    monkeypatch.setattr(restart, "codex_headless_preflight", lambda _: None)
    monkeypatch.setenv("TMUX_PANE", identity.pane)
    monkeypatch.setattr(restart, "restart_codex", lambda *_args, **_kwargs: restart._report("ready"))
    spawned = []
    monkeypatch.setattr(restart.subprocess, "Popen", lambda argv, **_: spawned.append(argv))
    assert restart.restart(identity.session, to_headless=True)["reason"] == "detached"
    assert json.loads(spawned[0][-2]) == restart.asdict(identity)
    assert spawned[0][-1] == "headless"


def test_detached_worker_passes_headless_intent(world, monkeypatch):
    identity, _, _ = world
    observed = []
    monkeypatch.setattr(
        restart, "restart", lambda *args, **kwargs: observed.append((args, kwargs)) or restart._report("busy")
    )
    request_id = "11111111-1111-4111-8111-111111111111"
    args = ["restart-detached", identity.session, request_id, json.dumps(restart.asdict(identity)), "headless"]
    assert restart.dispatch_internal_restart(args) == 1
    assert observed == [
        ((identity.session,), {"detached": True, "expected_codex_identity": identity, "to_headless": True})
    ]


def test_detached_codex_helper_refuses_changed_identity(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: replace(identity, generation="different"))
    result = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]}, expected_identity=identity)
    assert result["reason"] == "identity"
    assert sent == []


def test_detached_codex_helper_refuses_if_name_now_belongs_to_claude(world, monkeypatch, tmp_path):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "resolve_target", lambda _: (tmp_path, {"name": "different-client"}))
    monkeypatch.setattr(restart, "_pane", lambda _: (identity.session, identity.pane))
    monkeypatch.setattr(restart, "_check", lambda *_: restart._report("ready"))
    result = restart.restart(identity.session, check=True, detached=True, expected_codex_identity=identity)
    assert result["reason"] == "identity"


def test_detach_refuses_missing_idle_proof_without_spawning(world, monkeypatch):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "_codex_candidates", lambda _: [identity.session])
    monkeypatch.setattr(
        restart, "resolve_target", lambda _: (_ for _ in ()).throw(restart.Refusal("codex-restart-unavailable"))
    )
    monkeypatch.setattr(restart, "codex_host_evidence", lambda *_: None)
    monkeypatch.setenv("TMUX_PANE", identity.pane)
    spawned = []
    monkeypatch.setattr(restart.subprocess, "Popen", lambda argv, **_: spawned.append(argv))
    assert restart.restart(identity.session)["reason"] == "busy"
    assert not spawned


def test_detached_codex_outcome_is_written_to_announced_path(world, monkeypatch):
    identity, _, _ = world
    monkeypatch.setattr(restart, "restart", lambda *_args, **_kwargs: restart._report("busy"))
    request_id = "11111111-1111-4111-8111-111111111111"
    args = ["restart-detached", identity.session, request_id, json.dumps(restart.asdict(identity))]
    assert restart.dispatch_internal_restart(args) == 1
    path = restart.state_paths(identity.session)[1].parent / f"{identity.session}.{request_id}.detached.json"
    assert json.loads(path.read_text())["reason"] == "busy"


def test_detached_spawn_failure_is_recorded(world, monkeypatch):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "_codex_candidates", lambda _: [identity.session])
    monkeypatch.setattr(
        restart, "resolve_target", lambda _: (_ for _ in ()).throw(restart.Refusal("codex-restart-unavailable"))
    )
    monkeypatch.setenv("TMUX_PANE", identity.pane)
    monkeypatch.setattr(restart.subprocess, "Popen", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()))
    result = restart.restart(identity.session)
    assert result["reason"] == "unavailable"
    assert json.loads(Path(result["result_path"]).read_text())["reason"] == "unavailable"


def test_crash_after_signal_recovers_by_verifying_without_second_signal(world, monkeypatch):
    identity, settings, sent = world
    identity = replace(identity, thread="11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: identity)

    def crash(pid, sig):
        sent.append((pid, sig))
        raise SystemExit("actor died after signal")

    monkeypatch.setattr(restart.os, "kill", crash)
    with pytest.raises(SystemExit):
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})
    request = json.loads(restart.state_paths(identity.session)[2].read_text())
    assert request["status"] == "signalled"
    assert request["thread"] == identity.thread
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted", local="VERIFIED"))
    report = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})
    assert report["reason"] == "restarted"
    assert len(sent) == 1
    assert json.loads(restart.state_paths(identity.session)[2].read_text())["status"] == "retired"


def test_recovery_is_reachable_after_old_process_leaves_the_census(world, monkeypatch):
    identity, settings, sent = world
    identity = replace(identity, thread="11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: identity)

    def crash(pid, sig):
        sent.append((pid, sig))
        raise SystemExit("actor died after signal")

    monkeypatch.setattr(restart.os, "kill", crash)
    with pytest.raises(SystemExit):
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", lambda **_: {"codex_idle": ["adapter"]})
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted", local="VERIFIED"))

    def no_census(_):
        raise AssertionError("verification must not require the old process to remain in the census")

    monkeypatch.setattr(restart, "resolve_target", no_census)
    assert restart.restart(identity.session)["reason"] == "restarted"
    assert len(sent) == 1


def test_recovery_releases_lock_while_the_orphaned_child_launches(world, monkeypatch):
    identity, settings, _ = world
    identity = replace(identity, thread="11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: identity)

    def crash(_pid, _sig):
        raise SystemExit("actor died")

    monkeypatch.setattr(restart.os, "kill", crash)
    with pytest.raises(SystemExit):
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})

    def verify(*_):
        with restart.session_lock(identity.session):
            return restart._report("restarted", local="VERIFIED")

    monkeypatch.setattr(restart, "verify_codex_replacement", verify)
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"


def test_foreground_restart_keeps_initial_identity(world, monkeypatch):
    identity, settings, _ = world
    monkeypatch.setattr(restart.config, "load_config", dict)
    monkeypatch.setattr(restart.config, "read_restart_config", lambda _: settings)
    monkeypatch.setattr(restart, "load_commands", dict)
    monkeypatch.setattr(restart, "_codex_candidates", lambda _: [identity.session])
    monkeypatch.setattr(
        restart, "resolve_target", lambda _: (_ for _ in ()).throw(restart.Refusal("codex-restart-unavailable"))
    )
    monkeypatch.delenv("TMUX_PANE", raising=False)
    seen = {}
    monkeypatch.setattr(restart, "restart_codex", lambda *_, **kwargs: seen.update(kwargs) or {"reason": "ready"})
    restart.restart(identity.session)
    assert seen["expected_identity"] == identity


def test_expired_authorization_does_not_signal(world, monkeypatch):
    identity, settings, sent = world
    now = [100.0]
    calls = [0]
    publisher = restart.CodexPublisherEvidence("publisher-old", "1.0.0")
    monkeypatch.setattr(restart.time, "time", lambda: now[0])

    def evidence(*_):
        calls[0] += 1
        if calls[0] == 3:
            now[0] = 131.0
        return publisher

    monkeypatch.setattr(restart, "codex_host_evidence", evidence)
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted"))
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "expired"
    assert sent == []
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"
    assert len(sent) == 1


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="Codex signalling is unsupported on Windows")
def test_running_version_uses_project_direnv(monkeypatch, tmp_path):
    base = tmp_path / "base"
    project = tmp_path / "project"
    base.mkdir()
    project.mkdir()
    for path, version in ((base / "codex", "1.0.0"), (project / "codex", "2.0.0")):
        path.write_text(f"#!/bin/sh\necho codex-cli {version}\n")
        path.chmod(0o755)
    helper = base / "direnv"
    helper.write_text("placeholder")
    helper.chmod(0o755)
    shell = base / "bash"
    shell.write_text("placeholder")
    shell.chmod(0o755)
    proc = SimpleNamespace(environ=lambda: {"PATH": str(base)}, cwd=lambda: str(tmp_path))
    monkeypatch.setattr(restart.psutil, "Process", lambda _: proc)

    def run(argv, **kwargs):
        assert kwargs["env"]["AI_SESSION_NAME"] == "example"
        if argv[0] == str(helper):
            assert argv[1:] == ["export", "bash"]
            return SimpleNamespace(returncode=0, stdout=f'export PATH="{project}:$PATH"\n')
        assert argv == [str(shell)]
        assert str(project) in kwargs["input"]
        return SimpleNamespace(returncode=0, stdout="codex-cli 2.0.0\n")

    monkeypatch.setattr(restart.subprocess, "run", run)
    managed = SimpleNamespace(supervisor_pid=123, metadata={"ai_name": "example"})
    assert restart.codex_installed_version(managed) == "2.0.0"


def test_verification_refuses_process_that_exits_during_last_probe(world, monkeypatch, tmp_path):
    old, _, _ = world
    new = replace(old, pid=124, started_at=10.0)
    birth = ProcessIdentity("test", 1)
    managed = restart.Managed(old.session, old.pane, old.generation, 789, birth, 456, birth, birth, tmp_path, "", {})
    calls = [0]

    def identity(_):
        if calls[0] >= 2:
            raise restart.Refusal("identity")
        return new

    def evidence(*_):
        calls[0] += 1
        return restart.CodexPublisherEvidence("new", "2.0.0")

    monkeypatch.setattr(restart, "codex_restart_identity", identity)
    monkeypatch.setattr(restart, "codex_host_evidence", evidence)
    monkeypatch.setattr(restart, "_same", lambda *_: True)
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda _: SimpleNamespace(
            parents=lambda: [SimpleNamespace(pid=789)],
            is_running=lambda: True,
            status=lambda: "running",
            create_time=lambda: new.started_at,
        ),
    )
    result = restart.verify_codex_replacement(
        old, restart.CodexPublisherEvidence("old", "1.0.0"), managed, "2.0.0", ["adapter"], 0
    )
    assert result["reason"] == "verification-failed"


def test_readme_documents_host_and_nonce_contract():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    section = readme.split("Codex targets use a separate restart path.", 1)[1].split(
        "An installer can additionally", 1
    )[0]
    for field in ("`--host`", "`--nonce`", "`host`", "`nonce`"):
        assert field in section


def test_pre_signal_refusal_allows_retry(world, monkeypatch):
    identity, settings, sent = world
    publisher = restart.CodexPublisherEvidence("publisher-old", "1.0.0")
    calls = [0]

    def evidence(*_):
        calls[0] += 1
        return None if calls[0] == 3 else publisher

    monkeypatch.setattr(restart, "codex_host_evidence", evidence)
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted"))
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] != "restarted"
    assert sent == []
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"
    assert len(sent) == 1


def test_signal_call_error_stays_fenced(world, monkeypatch):
    identity, settings, _ = world

    def fail(*_):
        raise OSError("signal outcome unknown")

    monkeypatch.setattr(restart.signal, "pidfd_send_signal", fail)
    assert (
        restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"]
        == "verification-failed"
    )
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restart-fenced"


def test_macos_expiry_during_identity_check_never_signals(world, monkeypatch, tmp_path):
    identity, settings, sent = world
    now = [100.0]
    monkeypatch.setattr(restart.sys, "platform", "darwin")
    monkeypatch.setattr(restart.time, "time", lambda: now[0])

    def birth():
        now[0] = 131.0
        return identity.started_at

    monkeypatch.setattr(
        restart.psutil, "Process", lambda _: SimpleNamespace(cwd=lambda: str(tmp_path), create_time=birth)
    )
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "expired"
    assert sent == []


def test_blocked_direnv_uses_base_version_through_restart(world, monkeypatch, tmp_path):
    identity, settings, sent = world
    base = tmp_path / "base"
    base.mkdir()
    for name in ("codex", "direnv", "bash"):
        path = base / name
        path.write_text("placeholder")
        path.chmod(0o755)
    proc = SimpleNamespace(environ=lambda: {"PATH": str(base)}, cwd=lambda: str(tmp_path))
    monkeypatch.setattr(restart.psutil, "Process", lambda _: proc)
    monkeypatch.setattr(restart, "codex_installed_version", _REAL_INSTALLED_VERSION)
    managed = restart.codex_managed_gate(identity, settings)
    managed.metadata["ai_name"] = "example"

    def run(argv, **kwargs):
        assert kwargs["env"]["AI_SESSION_NAME"] == "example"
        if argv[0] == str(base / "direnv"):
            assert argv[1:] == ["export", "bash"]
            return SimpleNamespace(returncode=1, stdout="ignored")
        assert argv == [str(base / "bash")]
        assert kwargs["input"] == "\nexec codex --version\n"
        return SimpleNamespace(returncode=0, stdout="codex-cli 2.0.0\n")

    monkeypatch.setattr(restart.subprocess, "run", run)
    monkeypatch.setattr(restart, "verify_codex_replacement", lambda *_: restart._report("restarted"))
    assert restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})["reason"] == "restarted"
    assert len(sent) == 1


@pytest.mark.parametrize("direnv_status", [0, 1])
def test_headless_preflight_uses_the_replacement_environment(world, monkeypatch, tmp_path, direnv_status):
    identity, settings, _ = world
    base = tmp_path / "commands"
    base.mkdir()
    for name in ("direnv", "bash"):
        path = base / name
        path.write_text("placeholder")
        path.chmod(0o755)
    proc = SimpleNamespace(environ=lambda: {"PATH": str(base)}, cwd=lambda: str(tmp_path))
    monkeypatch.setattr(restart.psutil, "Process", lambda _: proc)
    managed = restart.codex_managed_gate(identity, settings)
    managed.metadata.update(ai_name="example", codex_args=["-m", "example"])
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[0] == str(base / "direnv"):
            return SimpleNamespace(returncode=direnv_status, stdout="export EXAMPLE=present")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(restart.subprocess, "run", run)
    restart.codex_headless_preflight(managed)
    assert calls[0][0] == [str(base / "direnv"), "export", "bash"]
    argv, kwargs = calls[1]
    assert argv == [str(base / "bash"), "-s", "--", "ai", "internal", "codex-headless-check", "-m", "example"]
    assert kwargs["env"]["AI_SESSION_NAME"] == "example"
    assert kwargs["cwd"] == tmp_path
    assert kwargs["input"] == ("export EXAMPLE=present" if direnv_status == 0 else "") + '\nexec "$@"\n'


def test_headless_preflight_refuses_a_failed_check(world, monkeypatch, tmp_path):
    identity, settings, _ = world
    base = tmp_path / "commands"
    base.mkdir()
    ai = base / "ai"
    ai.write_text("placeholder")
    ai.chmod(0o755)
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda _: SimpleNamespace(environ=lambda: {"PATH": str(base)}, cwd=lambda: str(tmp_path)),
    )
    managed = restart.codex_managed_gate(identity, settings)
    managed.metadata["ai_name"] = "example"
    monkeypatch.setattr(restart.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(restart.Refusal, match="headless"):
        restart.codex_headless_preflight(managed)


def test_headless_verification_needs_shared_and_recipient_evidence(world, monkeypatch, tmp_path):
    old, _, _ = world
    new = replace(old, pid=124, started_at=10.0)
    birth = ProcessIdentity("test", 1)
    managed = restart.Managed(old.session, old.pane, old.generation, 789, birth, 456, birth, birth, tmp_path, "", {})
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: new)
    monkeypatch.setattr(restart, "codex_host_evidence", lambda *_: restart.CodexPublisherEvidence("new", "2.0.0"))
    monkeypatch.setattr(restart, "_same", lambda *_: True)
    monkeypatch.setattr(
        restart.psutil,
        "Process",
        lambda _: SimpleNamespace(
            parents=lambda: [SimpleNamespace(pid=789)],
            is_running=lambda: True,
            status=lambda: "running",
            create_time=lambda: new.started_at,
        ),
    )
    available = [False]
    monkeypatch.setattr(restart, "codex_shared_replacement_proved", lambda *_: available[0])
    publisher = restart.CodexPublisherEvidence("old", "1.0.0")
    args = (old, publisher, managed, "2.0.0", ["adapter"], 0)
    assert restart.verify_codex_replacement(*args, require_shared=True)["reason"] == "verification-failed"
    available[0] = True
    assert restart.verify_codex_replacement(*args, require_shared=True)["reason"] == "restarted"


def test_headless_mode_is_persisted_only_for_the_verified_replacement(world, monkeypatch):
    old, _, _ = world
    new = replace(old, pid=124, started_at=10.0)
    monkeypatch.setattr(restart, "codex_restart_identity", lambda _: new)
    monkeypatch.setattr(restart, "codex_shared_replacement_proved", lambda *_: True)
    saved = []
    monkeypatch.setattr(restart.session_run_state, "persist_codex_headless", lambda *args: saved.append(args) or True)
    report = restart._report("restarted", replacement_pid=new.pid)
    assert restart.persist_verified_codex_headless(old, report, ["adapter"])
    assert saved == [(new.session, new.generation, new.pid, new.started_at)]
    saved.clear()
    report["replacement_pid"] = 999
    assert not restart.persist_verified_codex_headless(old, report, ["adapter"])
    assert not saved
    report["replacement_pid"] = new.pid
    monkeypatch.setattr(restart, "codex_shared_replacement_proved", lambda *_: False)
    assert not restart.persist_verified_codex_headless(old, report, ["adapter"])
    assert not saved


def test_already_detached_session_keeps_mode_on_restart(world, monkeypatch):
    identity, settings, sent = world
    monkeypatch.setattr(restart.session_run_state, "codex_headless_preference", lambda *_: True)
    checks = []
    monkeypatch.setattr(restart, "codex_headless_preflight", lambda _: checks.append("checked"))
    report = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]}, check=True)
    assert report["reason"] == "ready"
    assert checks == ["checked"]
    assert not sent


def test_restart_refuses_when_persisted_mode_cannot_be_read(world, monkeypatch):
    identity, settings, sent = world

    def unavailable(*_):
        raise ValueError("registry unavailable")

    monkeypatch.setattr(restart.session_run_state, "codex_headless_preference", unavailable)
    report = restart.restart_codex(identity.session, settings, {"codex_idle": ["adapter"]})
    assert report["reason"] == "unavailable"
    assert not sent
