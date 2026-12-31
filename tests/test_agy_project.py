"""The Antigravity project each repository's sessions are filed under."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from process_ownership import reap, spawn_owned

from ai_cli import agy_project, session_naming


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path / "home"
    projects_dir = tmp_path / "projects"
    repo = projects_dir / "myrepo"
    other = projects_dir / "otherrepo"
    for directory in (repo, other):
        subprocess.run(["git", "init", "-q", str(directory)], check=True)
    monkeypatch.setattr(agy_project.config, "_get_projects_dir", lambda: projects_dir)
    monkeypatch.setattr(session_naming, "host_id", lambda: "test-host")
    return home, repo


def _projects(home: Path) -> dict[str, dict]:
    directory = home / ".gemini" / "config" / "projects"
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in directory.glob("*.json")}


def _seed(home: Path, document: dict) -> None:
    directory = home / ".gemini" / "config" / "projects"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{document['id']}.json").write_text(json.dumps(document), encoding="utf-8")


def test_given_no_project_when_ensured_twice_then_one_is_made_and_reused(host):
    home, repo = host

    first = agy_project.ensure_project(repo, home)
    second = agy_project.ensure_project(repo, home)

    assert first == second
    assert _projects(home) == {first: {"id": first, "name": "myrepo", "projectResources": {}}}


def test_given_grants_on_the_default_project_when_a_project_is_made_then_they_apply_there(host):
    home, repo = host
    _seed(home, {"id": "default-cli-project", "name": "mine", "projectResources": {}, "permissionGrants": {"a": 1}})

    made = agy_project.ensure_project(repo, home)

    assert _projects(home)[made]["permissionGrants"] == {"a": 1}
    assert _projects(home)["default-cli-project"]["name"] == "mine"


@pytest.mark.parametrize("claimed", ["myrepo", "otherrepo"])
def test_given_a_default_project_named_after_a_repository_when_ensured_then_it_takes_the_machine_name(host, claimed):
    home, repo = host
    _seed(home, {"id": "default-cli-project", "name": claimed, "projectResources": {}})

    made = agy_project.ensure_project(repo, home)

    assert made != "default-cli-project"
    assert _projects(home)["default-cli-project"] == {
        "id": "default-cli-project",
        "name": "test-host",
        "projectResources": {},
    }


def test_given_two_launches_at_once_when_the_project_is_missing_then_only_one_is_made(host, tmp_path):
    home, repo = host
    go = tmp_path / "go"
    script = (
        "import sys, time; from pathlib import Path; from ai_cli import agy_project\n"
        "while not Path(sys.argv[3]).exists(): time.sleep(0.01)\n"
        "print(agy_project.ensure_project(Path(sys.argv[1]), Path(sys.argv[2])))\n"
    )
    launches = [
        spawn_owned([sys.executable, "-c", script, str(repo), str(home), str(go)], stdout=subprocess.PIPE, text=True)
        for _ in range(4)
    ]
    try:
        go.touch()
        answers = {launch.communicate(timeout=120)[0].strip() for launch in launches}
    finally:
        for launch in launches:
            reap(launch)

    assert len(answers) == 1
    assert [project["name"] for project in _projects(home).values()] == ["myrepo"]


def test_given_a_folder_outside_git_when_ensured_then_no_project_is_made(host, tmp_path):
    home, _ = host

    assert agy_project.ensure_project(tmp_path, home) is None
    assert _projects(home) == {}
