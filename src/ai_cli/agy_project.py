"""File each repository's Antigravity sessions under a project named after the repository."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import portalocker

from . import config, session_naming
from .atomic_file import replace_file, write_private

PROJECTS_REL_DIR = Path(".gemini") / "config" / "projects"
DEFAULT_PROJECT_ID = "default-cli-project"
_IDENTITY_KEYS = frozenset({"id", "name", "projectResources"})


def _load(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _save(path: Path, document: dict) -> None:
    staged = path.with_suffix(".pending")
    write_private(staged, (json.dumps(document, indent=2) + "\n").encode("utf-8"))
    replace_file(staged, path)


def _names_a_repository(name: object, repo: str) -> bool:
    if not isinstance(name, str) or not name or Path(name).name != name:
        return False
    return name == repo or (config._get_projects_dir() / name / ".git").exists()


def ensure_project(cwd: Path, home: Path | None = None) -> str | None:
    """Return the id of the project for ``cwd``'s repository, creating it once; None outside git."""
    from .session import _session_repo_root

    root = _session_repo_root(cwd)
    if root is None or not (root / ".git").is_dir():
        return None
    projects = (home or Path.home()) / PROJECTS_REL_DIR
    lock = config.get_xdg_state_home() / "sessions" / ".agy-projects.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    projects.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(str(lock), timeout=10):
        default_path = projects / f"{DEFAULT_PROJECT_ID}.json"
        default = _load(default_path)
        machine = session_naming.host_id()
        if machine and _names_a_repository(default.get("name"), root.name):
            _save(default_path, {**default, "name": machine})
        for path in sorted(projects.glob("*.json")):
            document = _load(path)
            if path.stem != DEFAULT_PROJECT_ID and document.get("name") == root.name:
                return str(document.get("id") or path.stem)
        project_id = str(uuid.uuid4())
        carried = {key: value for key, value in default.items() if key not in _IDENTITY_KEYS}
        _save(
            projects / f"{project_id}.json",
            {**carried, "id": project_id, "name": root.name, "projectResources": {}},
        )
        return project_id
