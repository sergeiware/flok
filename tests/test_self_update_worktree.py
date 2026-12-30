"""A worktree's own ``ai`` must not become the source of the host's shared install."""

import subprocess
from unittest.mock import patch

import pytest

from ai_cli.self_update import _auto_update_if_stale, _do_update_or_deploy


@pytest.fixture
def launch(tmp_path):
    """Update from ``source``; return the commands that would have changed the install."""
    main = tmp_path / "main"
    main.mkdir()
    (main / "pyproject.toml").write_text('[project]\nname = "flok-cli"\nversion = "0.1.0"\n')
    git = ["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "one"]):
        subprocess.run([*git, *args], check=True)
    worktree = tmp_path / "linked"
    subprocess.run([*git, "worktree", "add", "-q", str(worktree)], check=True)

    def run(source: str, *, configured: bool = False, editable: bool = False, update=_auto_update_if_stale):
        path = {"main": main, "worktree": worktree}[source]
        config = {"deploy": {"project_path": str(path)}} if configured else {}
        commands: list[list[str]] = []

        def record(cmd, **_kwargs):
            commands.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, "", "stopped by the test")

        with (
            patch("ai_cli.self_update._find_aicli_project_path", return_value=path),
            patch("ai_cli.self_update._running_uv_tool_venv", return_value=tmp_path if editable else None),
            patch("ai_cli.self_update._install_is_editable", return_value=editable),
            patch("ai_cli.self_update._tool_env_can_import", return_value=True),
            patch("ai_cli.config.get_xdg_state_home", return_value=tmp_path / "state"),
            patch("subprocess.run", side_effect=record),
        ):
            update(config)
        return commands

    return run


def test_given_a_linked_worktree_when_a_launch_updates_then_it_skips_and_says_so(launch, capsys):
    assert launch("worktree") == []
    assert "skipping auto-update" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("source", "chosen"),
    [("main", {}), ("worktree", {"configured": True}), ("worktree", {"editable": True})],
)
def test_given_a_main_checkout_or_a_chosen_worktree_when_a_launch_updates_then_it_installs(launch, source, chosen):
    assert any("--package-only" in command for command in launch(source, **chosen))


def test_given_a_linked_worktree_when_the_user_updates_then_it_refuses_and_names_the_setting(launch, capsys):
    with pytest.raises(SystemExit):
        launch("worktree", update=lambda config: _do_update_or_deploy(True, config))
    assert "[deploy] project_path" in capsys.readouterr().err
