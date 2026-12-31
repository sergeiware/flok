import os
from types import SimpleNamespace

import pytest

from ai_cli import codex_local_holders as holders

THREAD = "9c67eac6-4c17-4b7b-9d70-07918ab2fb2b"


@pytest.fixture(autouse=True)
def simulated_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(holders.os, "getuid", lambda: tmp_path.stat().st_uid, raising=False)
    monkeypatch.setattr(holders.os, "O_ACCMODE", 3, raising=False)


def setup_proc(tmp_path, mode):
    home = tmp_path / "home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    rollout = sessions / f"rollout-2026-{THREAD}.jsonl"
    rollout.write_text("", encoding="utf-8")
    process = tmp_path / "proc" / "123"
    (process / "fd").mkdir(parents=True)
    (process / "fdinfo").mkdir()
    (process / "fd" / "5").symlink_to(rollout)
    (process / "fdinfo" / "5").write_text(f"flags:\t{mode:o}\n", encoding="ascii")
    return home, tmp_path / "proc", rollout


@pytest.mark.parametrize(("mode", "expected"), [(os.O_RDONLY, set()), (os.O_WRONLY, {123}), (os.O_RDWR, {123})])
def test_only_writable_descriptors_count(tmp_path, monkeypatch, mode, expected):
    monkeypatch.setattr(holders.sys, "platform", "linux")
    home, proc, _ = setup_proc(tmp_path, mode)
    assert holders.rollout_writers(home, THREAD, proc=proc) == expected


@pytest.mark.parametrize(
    ("name", "refuses"),
    [("(sd-pam)", False), ("ssh-agent", False), ("systemd", False), ("chrome", False), ("codex", True)],
)
@pytest.mark.parametrize("closed", ["fd", "5"])
def test_only_a_system_helper_may_keep_its_descriptors_closed(tmp_path, monkeypatch, name, refuses, closed):
    monkeypatch.setattr(holders.sys, "platform", "linux")
    home, proc, rollout = setup_proc(tmp_path, os.O_RDWR)
    helper = proc / "77"
    (helper / "fd").mkdir(parents=True)
    (helper / "fd" / "5").symlink_to(rollout)
    (helper / "comm").write_text(f"{name}\n", encoding="utf-8")
    target = helper / "fd" if closed == "fd" else helper / "fd" / "5"
    guarded = "iterdir" if closed == "fd" else "stat"
    original = getattr(holders.Path, guarded)

    def denied(path, *args, **options):
        if path == target:
            raise PermissionError(13, "Permission denied")
        return original(path, *args, **options)

    monkeypatch.setattr(holders.Path, guarded, denied)
    if refuses:
        with pytest.raises(holders.Unavailable):
            holders.rollout_writers(home, THREAD, proc=proc)
    else:
        assert holders.rollout_writers(home, THREAD, proc=proc) == {123}


def test_descriptor_without_flags_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(holders.sys, "platform", "linux")
    home, proc, _ = setup_proc(tmp_path, os.O_RDWR)
    (proc / "123" / "fdinfo" / "5").write_text("pos: 0\n", encoding="ascii")
    with pytest.raises(holders.Unavailable):
        holders.rollout_writers(home, THREAD, proc=proc)


def test_missing_fdinfo_for_live_descriptor_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(holders.sys, "platform", "linux")
    home, proc, _ = setup_proc(tmp_path, os.O_RDWR)
    (proc / "123" / "fdinfo" / "5").unlink()
    with pytest.raises(holders.Unavailable):
        holders.rollout_writers(home, THREAD, proc=proc)


def test_ambiguous_rollout_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(holders.sys, "platform", "linux")
    home, proc, rollout = setup_proc(tmp_path, os.O_RDWR)
    (rollout.parent / f"rollout-other-{THREAD}.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(holders.Unavailable):
        holders.rollout_writers(home, THREAD, proc=proc)


def test_unsupported_platform_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(holders.sys, "platform", "win32")
    with pytest.raises(holders.Unavailable):
        holders.rollout_writers(tmp_path, THREAD)


@pytest.mark.parametrize(
    ("code", "out", "err", "expected"),
    [
        (1, "", "", set()),
        (0, "p123\nf4\nar\n", "", set()),
        (0, "p123\nf4\naw\nf5\nau\np124\nf3\nar\n", "", {123}),
    ],
)
def test_darwin_scan_parses_lsof_access_fields(tmp_path, monkeypatch, code, out, err, expected):
    monkeypatch.setattr(holders.sys, "platform", "darwin")
    home, proc, _ = setup_proc(tmp_path, os.O_RDWR)
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=code, stdout=out, stderr=err)

    monkeypatch.setattr(holders.subprocess, "run", run)
    assert holders.rollout_writers(home, THREAD, proc=proc) == expected
    assert calls[0][0][:7] == ["lsof", "-n", "-a", "-u", str(os.getuid()), "-F", "pfa"]


@pytest.mark.parametrize(
    ("code", "out", "err"),
    [(1, "", "missing file"), (0, "p123\nf4\n", ""), (0, "p123\nf4\na?\n", ""), (1, "p123\n", "")],
)
def test_darwin_scan_refuses_lsof_errors_or_incomplete_results(tmp_path, monkeypatch, code, out, err):
    monkeypatch.setattr(holders.sys, "platform", "darwin")
    home, proc, _ = setup_proc(tmp_path, os.O_RDWR)
    monkeypatch.setattr(
        holders.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=code, stdout=out, stderr=err)
    )
    with pytest.raises(holders.Unavailable):
        holders.rollout_writers(home, THREAD, proc=proc)


def test_darwin_scan_refuses_a_replaced_rollout(tmp_path, monkeypatch):
    monkeypatch.setattr(holders.sys, "platform", "darwin")
    home, proc, rollout = setup_proc(tmp_path, os.O_RDWR)

    def run(*_args, **_kwargs):
        replacement = rollout.with_name("replacement")
        replacement.write_text("new", encoding="utf-8")
        replacement.replace(rollout)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(holders.subprocess, "run", run)
    with pytest.raises(holders.Unavailable):
        holders.rollout_writers(home, THREAD, proc=proc)
