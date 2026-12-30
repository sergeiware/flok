from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from click.testing import CliRunner

from ai_cli.main import _COPIER_COMMANDS, _cli_group


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_template_with_stale_tag(template_dir: Path) -> tuple[str, str]:
    template_dir.mkdir(parents=True, exist_ok=True)
    _git(template_dir, "init", "-b", "main")
    _git(template_dir, "config", "user.name", "Test User")
    _git(template_dir, "config", "user.email", "test@example.com")
    (template_dir / "copier.yml").write_text(
        "project_name:\n  type: str\n  default: demo\n",
        encoding="utf-8",
    )
    (template_dir / "marker.txt.jinja").write_text(
        "old-tag-v1:{{ project_name }}\n",
        encoding="utf-8",
    )
    (template_dir / "{{ _copier_conf.answers_file }}.jinja").write_text(
        "{{ _copier_answers|to_nice_yaml }}\n",
        encoding="utf-8",
    )
    _git(template_dir, "add", ".")
    _git(template_dir, "commit", "-m", "initial template")
    _git(template_dir, "tag", "v1.0.0")
    tag_commit = _git(template_dir, "rev-parse", "HEAD")

    (template_dir / "marker.txt.jinja").write_text(
        "current-main:{{ project_name }}\n",
        encoding="utf-8",
    )
    _git(template_dir, "add", "marker.txt.jinja")
    _git(template_dir, "commit", "-m", "newer main commit without tag")
    main_commit = _git(template_dir, "rev-parse", "HEAD")
    return tag_commit, main_commit


def test_copier_copy_renders_main_instead_of_stale_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    projects_dir = tmp_path / "projects"
    template_dir = projects_dir / "project-template"
    _tag_commit, _main_commit = _make_template_with_stale_tag(template_dir)
    dest_dir = projects_dir / "new-app"

    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: projects_dir)
    runner = CliRunner()
    result = runner.invoke(_cli_group, ["copier-copy", str(dest_dir), "--defaults"])

    assert result.exit_code == 0, result.output
    assert (dest_dir / "marker.txt").read_text(encoding="utf-8") == "current-main:demo\n"
    answers = yaml.safe_load((dest_dir / ".copier-answers.yml").read_text(encoding="utf-8"))
    assert answers["_commit"] != "v1.0.0"
    assert any(cmd.name == "copier-copy" for cmd in _COPIER_COMMANDS)


def test_copier_copy_never_passes_trust_for_external_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    projects_dir = tmp_path / "projects"
    own_template = projects_dir / "project-template"
    own_template.mkdir(parents=True)
    external_template = tmp_path / "other-template"
    external_template.mkdir(parents=True)
    dest_dir = tmp_path / "out"

    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: projects_dir)
    captured: list[list[str]] = []

    def fake_run(_tag, _op, cmd, **_kwargs):
        captured.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    runner = CliRunner()
    with patch("ai_cli.copier_update._out.run_relayed", side_effect=fake_run):
        res_own = runner.invoke(_cli_group, ["copier-copy", str(dest_dir), "--defaults"])
        res_ext = runner.invoke(
            _cli_group,
            ["copier-copy", str(dest_dir), "--template", str(external_template), "--defaults"],
        )
        res_url = runner.invoke(
            _cli_group,
            ["copier-copy", str(dest_dir), "--template", "https://example.com/third-party/template.git", "--defaults"],
        )

    assert res_own.exit_code == 0, res_own.output
    assert res_ext.exit_code == 0, res_ext.output
    assert res_url.exit_code == 0, res_url.output
    assert "--trust" in captured[0]
    assert "--vcs-ref" in captured[0]
    assert "--trust" not in captured[1]
    assert "--trust" not in captured[2]


def test_copier_copy_forwards_overwrite_and_data_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    projects_dir = tmp_path / "projects"
    template_dir = projects_dir / "project-template"
    _make_template_with_stale_tag(template_dir)
    dest_dir = projects_dir / "existing-app"
    dest_dir.mkdir(parents=True)
    (dest_dir / "marker.txt").write_text("stale\n", encoding="utf-8")

    monkeypatch.setattr("ai_cli.config._get_projects_dir", lambda: projects_dir)
    runner = CliRunner()
    result = runner.invoke(
        _cli_group,
        ["copier-copy", str(dest_dir), "--defaults", "--overwrite", "--data", "project_name=alpha"],
    )

    assert result.exit_code == 0, result.output
    assert (dest_dir / "marker.txt").read_text(encoding="utf-8") == "current-main:alpha\n"
