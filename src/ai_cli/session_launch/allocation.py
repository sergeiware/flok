"""What ``ai internal allocate-session-name`` settles before it reserves a name."""

from __future__ import annotations

from pathlib import Path

from .. import config as _config
from .. import launch_reporter as _launch_reporter
from .. import session as _session
from .. import session_naming as _session_naming
from . import slug_gate as _slug_gate
from .identity import _NamingRequest


def owning_repo(project: str, project_prefix: str) -> Path:
    """The registered repository the session belongs to, or a naming refusal."""
    if project:
        aliases = _config.get_project_aliases(project=project, prefix=project_prefix)
        owner = _config._find_project_dir(_config.resolve_project_alias(project, aliases))
    else:
        owner = _session.detect_repo_root()
    if owner is None:
        raise _session_naming.naming_refusal("repo registration", project, "select a registered owning repository")
    return Path(owner)


def require_approval(
    engine: str, name: str, naming: _NamingRequest, project_prefix: str, config: dict, *, firstmate: bool
) -> None:
    """Exit 1 when an AI session on this host reserves a slugged name itself.

    A remote launch reaches this over ssh, without a terminal or an AI client above it; its own
    host has checked the slug already.
    """
    if agent := _slug_gate.parent_agent():
        _slug_gate.require_approval(
            engine=engine,
            name=name,
            naming=naming,
            project_prefix=project_prefix,
            repo_alias=project_prefix,
            config=config,
            approval="",
            firstmate=firstmate,
            remote=False,
            dry_run=False,
            reporter=_launch_reporter.active(),
            agent=agent,
        )
