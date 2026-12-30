"""Verify Flok package metadata, entry points, and self-update recognition."""

import tomllib
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

from ai_cli import cli_help, self_update

REPO = Path(__file__).resolve().parents[1]


def test_given_pyproject_when_parsed_then_flok_package_and_cli_alias_are_declared():
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]

    assert project["name"] == "flok-cli"
    assert project["scripts"]["flok"] == "ai_cli._entry:main"
    assert project["scripts"]["ai"] == "ai_cli._entry:main"
    assert project["urls"]["Repository"] == "https://github.com/sergeiware/flok"


def test_given_flok_pyproject_when_checking_installed_release_then_it_is_recognized(tmp_path: Path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "flok-cli"\nversion = "0.9.0"\n', encoding="utf-8")

    assert self_update._installed_release_is_newer(pyproject, "0.10.0") is True
    assert self_update._installed_release_is_newer(pyproject, "0.9.0") is False


def test_given_flok_metadata_when_reading_repository_url_then_flok_repo_is_returned():
    class _FakeMeta:
        def get_all(self, key: str):
            if key == "Project-URL":
                return ["Repository, https://github.com/sergeiware/flok"]
            return []

    with patch.object(metadata, "metadata", return_value=_FakeMeta()) as mock_meta:
        assert cli_help.repository_url() == "https://github.com/sergeiware/flok"
        mock_meta.assert_called_once_with("flok-cli")


def test_given_pyproject_when_checking_sdist_config_then_explicit_allowlist_is_used():
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    sdist = data["tool"]["hatch"]["build"]["targets"]["sdist"]

    assert "only-include" in sdist
    assert "exclude" not in sdist
    assert set(sdist["only-include"]) == {
        "src/ai_cli",
        "config/copier-update.toml",
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "LICENSE-Apache-2.0",
        "NOTICE.upstream",
        "CHANGELOG.md",
    }
    copier_defaults = tomllib.loads((REPO / "config" / "copier-update.toml").read_text(encoding="utf-8"))
    assert copier_defaults["copier_update"]["canonical_source_repo"] == ""
