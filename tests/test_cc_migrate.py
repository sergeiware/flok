"""Tests for ai_cli.cc_migrate — transcript migration between project roots.

The scenario under test: a Claude Code session was launched at a repo root, so
its transcript lives in the repo root's ~/.claude/projects/<slug>/ directory.
``ai c <n>`` (bare mode) resumes worktree sessions by scanning the *worktree's*
project directory for a transcript whose customTitle matches the ai_name, so
the transcript must be moved there — with recorded cwd fields rewritten — for
resume to find it.
"""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from ai_cli.cc_migrate import (
    _rewrite_line,
    cc_project_dir,
    find_transcript,
    migrate_session,
    transcript_title,
)
from ai_cli.main import _cli_group


def _record(**kw):
    return json.dumps(kw, separators=(",", ":"))


@pytest.fixture
def roots(tmp_path):
    """A fake repo root + worktree root + claude home, with one titled session."""
    repo = tmp_path / "projects" / "myproject"
    worktree = repo / ".worktrees" / "myproject-2"
    worktree.mkdir(parents=True)
    claude_home = tmp_path / "claude-home"

    src_dir = cc_project_dir(repo, claude_home)
    src_dir.mkdir(parents=True)
    uuid = "11111111-2222-4333-8444-555555555555"
    lines = [
        _record(type="user", sessionId=uuid, cwd=str(repo), customTitle="myproject-2", version="2.1.220"),
        _record(type="assistant", sessionId=uuid, cwd=str(repo), customTitle="myproject-2"),
        _record(type="user", sessionId=uuid, cwd=str(repo / "docs"), originalCwd=str(repo)),
        "not json at all",
        _record(type="user", sessionId=uuid, cwd=str(tmp_path / "elsewhere")),
    ]
    (src_dir / f"{uuid}.jsonl").write_text("\n".join(lines) + "\n")
    sidecar = src_dir / uuid / "tool-results"
    sidecar.mkdir(parents=True)
    (sidecar / "r1.json").write_text("{}")
    return {"repo": repo, "worktree": worktree, "home": claude_home, "uuid": uuid, "src_dir": src_dir}


# ---- cc_project_dir --------------------------------------------------------


def test_project_dir_given_underscored_path_when_slugified_then_every_nonalnum_becomes_dash(tmp_path):
    d = cc_project_dir(Path("/ho" + "me/me/my_proj.x"), tmp_path)
    assert d == tmp_path / "projects" / "-home-me-my-proj-x"


def test_given_windows_root_cwd_when_rewritten_then_exact_root_is_replaced():
    source_root = r"C:\Us" + r"ers\user\projects\myproject"
    dest_root = r"D:\worktrees\myproject-1"

    rewritten = _rewrite_line(_record(cwd=source_root, originalCwd=source_root) + "\n", source_root, dest_root)

    assert json.loads(rewritten) == {"cwd": dest_root, "originalCwd": dest_root}


def test_given_windows_nested_cwd_when_rewritten_then_backslash_suffix_is_preserved():
    source_root = r"C:\Us" + r"ers\user\projects\myproject"
    dest_root = r"D:\worktrees\myproject-1"
    nested_cwd = source_root + r"\docs"
    nested_original_cwd = source_root + r"\.worktrees\myproject-2"

    rewritten = _rewrite_line(_record(cwd=nested_cwd, originalCwd=nested_original_cwd) + "\n", source_root, dest_root)

    assert json.loads(rewritten) == {
        "cwd": dest_root + r"\docs",
        "originalCwd": dest_root + r"\.worktrees\myproject-2",
    }


# ---- find_transcript / transcript_title ------------------------------------


def test_find_given_title_when_present_then_returns_matching_transcript(roots):
    found = find_transcript(roots["src_dir"], title="myproject-2")
    assert found is not None and found.name == f"{roots['uuid']}.jsonl"


def test_find_given_uuid_when_present_then_filename_match_wins(roots):
    found = find_transcript(roots["src_dir"], session_id=roots["uuid"])
    assert found is not None and found.stem == roots["uuid"]


def test_find_given_unknown_title_when_searched_then_returns_none(roots):
    assert find_transcript(roots["src_dir"], title="nope") is None


def test_title_given_titled_transcript_when_read_then_title_returned(roots):
    assert transcript_title(roots["src_dir"] / f"{roots['uuid']}.jsonl") == "myproject-2"


# ---- renamed transcripts: the title in effect is the LAST record ------------
#
# Claude Code appends a fresh ``customTitle`` record on every rename instead of
# rewriting the first one, so a transcript carries its whole naming history and
# the title in effect is whichever record was written last.  Reading the FIRST
# record made a renamed-away session keep answering to a name it no longer has,
# which both hid it under its current name and let it collide with whoever owns
# the old one.


@pytest.fixture
def renamed(tmp_path):
    """A transcript first titled ``myproject-old``, since renamed to ``myproject-new``."""
    repo = tmp_path / "projects" / "myproject"
    repo.mkdir(parents=True)
    claude_home = tmp_path / "claude-home"
    src_dir = cc_project_dir(repo, claude_home)
    src_dir.mkdir(parents=True)
    uuid = "99999999-8888-4777-8666-555555555555"
    lines = [
        _record(type="user", sessionId=uuid, cwd=str(repo), customTitle="myproject-old"),
        _record(type="assistant", sessionId=uuid, cwd=str(repo)),
        _record(type="user", sessionId=uuid, cwd=str(repo), customTitle="myproject-mid"),
        _record(type="assistant", sessionId=uuid, cwd=str(repo), customTitle="myproject-new"),
    ]
    (src_dir / f"{uuid}.jsonl").write_text("\n".join(lines) + "\n")
    return {"src_dir": src_dir, "uuid": uuid}


def test_title_given_renamed_transcript_when_read_then_current_title_returned(renamed):
    assert transcript_title(renamed["src_dir"] / f"{renamed['uuid']}.jsonl") == "myproject-new"


def test_find_given_current_title_of_renamed_transcript_when_searched_then_found(renamed):
    found = find_transcript(renamed["src_dir"], title="myproject-new")
    assert found is not None and found.stem == renamed["uuid"]


def test_find_given_superseded_title_of_renamed_transcript_when_searched_then_not_found(renamed):
    """A name the transcript no longer holds must not resolve to it.

    This is the half that manufactures phantom collisions: while a renamed-away
    transcript still answered to its original title, it claimed that title
    against the live session actually using it.
    """
    assert find_transcript(renamed["src_dir"], title="myproject-old") is None
    assert find_transcript(renamed["src_dir"], title="myproject-mid") is None


# ---- migrate_session: happy path --------------------------------------------


def test_migrate_given_titled_session_when_moved_then_dest_has_rewritten_cwds(roots):
    result = migrate_session(roots["repo"], roots["worktree"], title="myproject-2", claude_home=roots["home"])
    dest_dir = cc_project_dir(roots["worktree"], roots["home"])
    dest = dest_dir / f"{roots['uuid']}.jsonl"
    assert result.dest_jsonl == dest and dest.is_file()

    records = []
    for raw in dest.read_text().splitlines():
        try:
            records.append(json.loads(raw))
        except json.JSONDecodeError:
            records.append(raw)
    wt = str(roots["worktree"])
    assert records[0]["cwd"] == wt
    assert records[1]["cwd"] == wt
    # Subpath rewrites keep the suffix; originalCwd is rewritten too.
    assert Path(records[2]["cwd"]) == Path(wt) / "docs"
    assert records[2]["originalCwd"] == wt
    # Non-JSON lines and unrelated paths are byte-preserved.
    assert records[3] == "not json at all"
    assert "elsewhere" in records[4]["cwd"]
    assert result.lines == 5 and result.rewritten == 3


def test_migrate_given_move_semantics_when_done_then_source_jsonl_and_sidecar_gone(roots):
    migrate_session(roots["repo"], roots["worktree"], title="myproject-2", claude_home=roots["home"])
    assert not (roots["src_dir"] / f"{roots['uuid']}.jsonl").exists()
    assert not (roots["src_dir"] / roots["uuid"]).exists()
    dest_dir = cc_project_dir(roots["worktree"], roots["home"])
    assert (dest_dir / roots["uuid"] / "tool-results" / "r1.json").is_file()


def test_migrate_given_keep_source_when_copied_then_source_still_present(roots):
    result = migrate_session(
        roots["repo"], roots["worktree"], title="myproject-2", keep_source=True, claude_home=roots["home"]
    )
    assert not result.moved
    assert (roots["src_dir"] / f"{roots['uuid']}.jsonl").is_file()
    assert (roots["src_dir"] / roots["uuid"]).is_dir()
    assert result.dest_jsonl.is_file()


def test_migrate_given_source_mtime_when_migrated_then_dest_mtime_preserved(roots):
    import os

    src = roots["src_dir"] / f"{roots['uuid']}.jsonl"
    os.utime(src, (1_000_000_000, 1_000_000_000))
    result = migrate_session(roots["repo"], roots["worktree"], title="myproject-2", claude_home=roots["home"])
    assert result.dest_jsonl.stat().st_mtime == pytest.approx(1_000_000_000)


def test_migrate_given_preserve_cwd_when_migrated_then_no_rewrites(roots):
    result = migrate_session(
        roots["repo"], roots["worktree"], title="myproject-2", preserve_cwd=True, claude_home=roots["home"]
    )
    assert result.rewritten == 0
    first = json.loads(result.dest_jsonl.read_text().splitlines()[0])
    assert first["cwd"] == str(roots["repo"])


def test_migrate_given_uuid_selector_when_used_then_same_transcript_found(roots):
    result = migrate_session(roots["repo"], roots["worktree"], session_id=roots["uuid"], claude_home=roots["home"])
    assert result.dest_jsonl.stem == roots["uuid"]


def test_migrate_given_dry_run_when_invoked_then_nothing_written(roots):
    result = migrate_session(
        roots["repo"], roots["worktree"], title="myproject-2", dry_run=True, claude_home=roots["home"]
    )
    assert result.dry_run and not result.moved
    assert result.lines == 5 and result.rewritten == 3
    assert not cc_project_dir(roots["worktree"], roots["home"]).exists()
    assert (roots["src_dir"] / f"{roots['uuid']}.jsonl").is_file()


# ---- migrate_session: failure paths ------------------------------------------


def test_migrate_given_no_selector_when_called_then_raises(roots):
    with pytest.raises(ValueError, match="title or a session UUID"):
        migrate_session(roots["repo"], roots["worktree"], claude_home=roots["home"])


def test_migrate_given_missing_dest_root_when_called_then_raises(roots):
    with pytest.raises(ValueError, match="does not exist"):
        migrate_session(
            roots["repo"], roots["repo"] / ".worktrees" / "nope", title="myproject-2", claude_home=roots["home"]
        )


def test_migrate_given_unknown_title_when_called_then_raises_naming_the_title(roots):
    with pytest.raises(ValueError, match="myproject-9"):
        migrate_session(roots["repo"], roots["worktree"], title="myproject-9", claude_home=roots["home"])


def test_migrate_given_existing_dest_when_no_force_then_raises_and_source_untouched(roots):
    dest_dir = cc_project_dir(roots["worktree"], roots["home"])
    dest_dir.mkdir(parents=True)
    (dest_dir / f"{roots['uuid']}.jsonl").write_text("occupied\n")
    with pytest.raises(ValueError, match="already exists"):
        migrate_session(roots["repo"], roots["worktree"], title="myproject-2", claude_home=roots["home"])
    assert (roots["src_dir"] / f"{roots['uuid']}.jsonl").is_file()


def test_migrate_given_existing_dest_when_forced_then_overwritten(roots):
    dest_dir = cc_project_dir(roots["worktree"], roots["home"])
    dest_dir.mkdir(parents=True)
    (dest_dir / f"{roots['uuid']}.jsonl").write_text("occupied\n")
    result = migrate_session(
        roots["repo"], roots["worktree"], title="myproject-2", force=True, claude_home=roots["home"]
    )
    assert result.lines == 5
    assert "occupied" not in result.dest_jsonl.read_text()


def test_migrate_given_title_mismatch_when_dest_name_differs_then_warns(roots):
    other = roots["repo"] / ".worktrees" / "myproject-7"
    other.mkdir(parents=True)
    result = migrate_session(roots["repo"], other, title="myproject-2", claude_home=roots["home"])
    assert any("myproject-7" in w for w in result.warnings)


def _source_transcript(roots):
    return roots["src_dir"] / f"{roots['uuid']}.jsonl"


def _mark_live(home, **record):
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    (home / "sessions" / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), **record}))


def test_migrate_given_same_source_and_destination_when_forced_then_refused_and_transcript_kept(roots):
    before = _source_transcript(roots).read_bytes()
    with pytest.raises(ValueError, match="same transcript"):
        migrate_session(roots["repo"], roots["repo"], title="myproject-2", force=True, claude_home=roots["home"])
    assert _source_transcript(roots).read_bytes() == before


@pytest.mark.parametrize("identified_by", ["session_id", "name_and_cwd"])
def test_migrate_given_running_session_when_migrated_then_refused_and_nothing_written(roots, identified_by):
    if identified_by == "session_id":
        _mark_live(roots["home"], sessionId=roots["uuid"], name="renamed", cwd=str(roots["repo"]))
    else:
        _mark_live(roots["home"], name="myproject-2", cwd=str(roots["repo"].resolve()))
    with pytest.raises(ValueError, match="still running"):
        migrate_session(roots["repo"], roots["worktree"], title="myproject-2", claude_home=roots["home"])
    assert _source_transcript(roots).is_file()
    assert not cc_project_dir(roots["worktree"], roots["home"]).exists()


def test_migrate_command_given_running_session_when_invoked_then_exits_nonzero(roots, tmp_path, monkeypatch):
    user_home = tmp_path / "user"
    user_home.mkdir()
    shutil.copytree(roots["home"], user_home / ".claude")
    _mark_live(user_home / ".claude", sessionId=roots["uuid"], cwd=str(roots["repo"]))
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    result = CliRunner().invoke(
        _cli_group,
        ["migrate-transcript", str(roots["worktree"]), "-s", str(roots["repo"]), "-u", roots["uuid"]],
    )
    assert result.exit_code == 1
    assert "still running" in result.output


def test_migrate_given_interrupted_copy_when_forced_then_previous_destination_is_intact(roots, monkeypatch):
    dest_dir = cc_project_dir(roots["worktree"], roots["home"])
    dest_dir.mkdir(parents=True)
    occupied = dest_dir / f"{roots['uuid']}.jsonl"
    occupied.write_text("occupied\n")

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "utime", interrupt)
    with pytest.raises(KeyboardInterrupt):
        migrate_session(roots["repo"], roots["worktree"], title="myproject-2", force=True, claude_home=roots["home"])
    assert occupied.read_text() == "occupied\n"
    assert list(dest_dir.iterdir()) == [occupied]
    assert _source_transcript(roots).is_file()


def _occupied_destination(roots):
    dest_dir = cc_project_dir(roots["worktree"], roots["home"])
    dest_dir.mkdir(parents=True)
    (dest_dir / f"{roots['uuid']}.jsonl").write_text("occupied\n")
    return dest_dir


def _migrate(roots, **kwargs):
    return migrate_session(roots["repo"], roots["worktree"], title="myproject-2", claude_home=roots["home"], **kwargs)


def test_migrate_given_existing_destination_sidecar_when_forced_then_replaced_and_old_one_set_aside(roots):
    dest_dir = _occupied_destination(roots)
    (dest_dir / roots["uuid"]).mkdir()
    (dest_dir / roots["uuid"] / "only-in-destination").write_text("keep")
    _migrate(roots, force=True)
    assert (dest_dir / roots["uuid"] / "tool-results" / "r1.json").is_file()
    assert not (dest_dir / roots["uuid"] / roots["uuid"]).exists()
    assert [p.read_text() for p in dest_dir.glob(f"{roots['uuid']}.replaced-*/only-in-destination")] == ["keep"]
    assert not (roots["src_dir"] / roots["uuid"]).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
def test_migrate_given_link_in_destination_sidecar_when_forced_then_link_target_untouched(roots, tmp_path):
    dest_dir = _occupied_destination(roots)
    outside = tmp_path / "outside.json"
    outside.write_text("mine")
    (dest_dir / roots["uuid"] / "tool-results").mkdir(parents=True)
    (dest_dir / roots["uuid"] / "tool-results" / "r1.json").symlink_to(outside)
    _migrate(roots, force=True)
    assert outside.read_text() == "mine"


def test_migrate_given_sidecar_copy_failure_when_forced_then_destination_and_source_intact(roots, monkeypatch):
    dest_dir = _occupied_destination(roots)

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copytree", fail)
    with pytest.raises(OSError, match="disk full"):
        _migrate(roots, force=True)
    assert [p.name for p in dest_dir.iterdir()] == [f"{roots['uuid']}.jsonl"]
    assert (dest_dir / f"{roots['uuid']}.jsonl").read_text() == "occupied\n"
    assert _source_transcript(roots).is_file()


def test_migrate_given_record_appended_during_copy_when_moved_then_source_kept(roots, monkeypatch):
    real_utime = os.utime

    def append_then_utime(path, *args, **kwargs):
        with _source_transcript(roots).open("a") as out:
            out.write("late record\n")
        real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", append_then_utime)
    with pytest.raises(ValueError, match="changed during migration"):
        _migrate(roots)
    assert "late record" in _source_transcript(roots).read_text()
    assert (roots["src_dir"] / roots["uuid"]).is_dir()


def test_migrate_given_destination_created_during_copy_when_not_forced_then_not_overwritten(roots, monkeypatch):
    dest = cc_project_dir(roots["worktree"], roots["home"]) / f"{roots['uuid']}.jsonl"
    real_utime = os.utime

    def occupy_then_utime(path, *args, **kwargs):
        dest.write_text("someone else\n")
        real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", occupy_then_utime)
    with pytest.raises(ValueError, match="already exists"):
        _migrate(roots)
    assert dest.read_text() == "someone else\n"
    assert _source_transcript(roots).is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
def test_migrate_given_running_session_recorded_through_a_link_when_migrated_then_refused(roots, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(roots["repo"], target_is_directory=True)
    _mark_live(roots["home"], name="myproject-2", cwd=str(alias))
    with pytest.raises(ValueError, match="still running"):
        _migrate(roots)
