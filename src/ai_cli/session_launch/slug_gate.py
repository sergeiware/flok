"""Refuse a new session with a descriptive slug in its name unless a person launches it or approved the slug."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import psutil

from .. import config as _config
from .. import firstmate as _firstmate
from .. import output as _out
from .. import session as _session
from .. import session_naming, tmux_binary
from ..launch_reporter import LaunchReporter

if TYPE_CHECKING:
    from .identity import _NamingRequest

APPROVAL_OPT = "--slug-approval"
APPROVAL_LOG = "slug-approvals.jsonl"

_AGENT_PROCESSES = frozenset({"claude", "codex", "agy", "pi"})
_AGENT_PACKAGES = {"claude-code": "claude", "pi-coding-agent": "pi"}
_INTERPRETER = re.compile(r"(?:node|bun|deno|cmd|powershell|pwsh|(?:ba|z|da|fi)?sh|python[\d.]*)$")
_OPTION = re.compile(r"-|/[a-z]$|(?:run|exec|x)$", re.IGNORECASE)
_SCRIPT_SUFFIX = re.compile(r"\.(?:exe|cmd|bat|ps1|[cm]?js)$")
_PATH_BREAK = re.compile(r"[\\/]")
_NO_TMUX_SERVER = re.compile(r"no server running|error connecting to .*\((?:No such file|Connection refused)")
_APPROVAL_TIMEOUT_SECONDS = 60
_TMUX_TIMEOUT_SECONDS = 10


def _process_words(process: psutil.Process) -> set[str]:
    """The program names of a process: its own, and those of the script an interpreter runs.

    A system process of another user hides its command line, never its name.
    """
    words = [process.name()]
    try:
        program, *arguments = process.cmdline() or [""]
    except (psutil.AccessDenied, psutil.ZombieProcess, OSError, SystemError):
        program, arguments = "", []
    words.append(program)
    if any(_INTERPRETER.match(_program_name(word)) for word in words):
        scripts = _script_candidates(arguments)
        words += scripts
        named = [word for word in scripts if _SCRIPT_SUFFIX.search(word.lower())]
        words += [
            _AGENT_PACKAGES[part] for word in named for part in _PATH_BREAK.split(word) if part in _AGENT_PACKAGES
        ]
    return {_program_name(word) for word in words}


def _script_candidates(arguments: list[str]) -> list[str]:
    """The arguments that can be the interpreter's script: up to the first one no option can own as its value."""
    candidates, after_option = [], False
    for word in arguments:
        if _OPTION.match(word):
            after_option = True
            continue
        if not candidates or _PATH_BREAK.search(word) or _SCRIPT_SUFFIX.search(word.lower()):
            candidates.append(word)
        if not after_option:
            break
        after_option = False
    return candidates


def _program_name(word: str) -> str:
    """The lower-case name a path runs; Claude Code's own binary is named after its version."""
    *folders, name = _PATH_BREAK.split(word.lower())
    return "claude" if folders[-2:] == ["claude", "versions"] else _SCRIPT_SUFFIX.sub("", name)


def parent_agent() -> str | None:
    """The AI client among this process's parents, if there is one."""
    try:
        for parent in psutil.Process().parents():
            with contextlib.suppress(psutil.NoSuchProcess):
                if found := _AGENT_PROCESSES & _process_words(parent):
                    return min(found)
    except (psutil.Error, OSError, SystemError) as exc:
        return f"a process whose parents cannot be read ({type(exc).__name__})"
    return None


def _unwatched_pane() -> str | None:
    """Why the tmux pane this runs in shows no person: nobody is attached to it, or tmux cannot say.

    ``TMUX`` alone does not place a process in a pane, since a program started from one passes it on
    to terminals of its own; the terminal has to be the pane's.
    """
    if sys.platform == "win32" or not os.environ.get("TMUX"):
        return None
    try:
        terminal = os.ttyname(sys.stdin.fileno())
        listed = subprocess.run(
            tmux_binary.argv("list-panes", "-a", "-F", "#{session_attached} #{pane_tty}"),
            capture_output=True,
            text=True,
            timeout=_TMUX_TIMEOUT_SECONDS,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        return None if _NO_TMUX_SERVER.search(exc.stderr or "") else "a tmux pane whose viewers cannot be read"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "a tmux pane whose viewers cannot be read"
    viewers = {count for count, _, tty in (row.partition(" ") for row in listed.stdout.splitlines()) if tty == terminal}
    return "a tmux pane nobody is attached to" if viewers == {"0"} else None


def launching_agent() -> str | None:
    """What started this launch when no person can be shown to have: an AI client, or a process no person watches."""
    if agent := parent_agent():
        return agent
    return _unwatched_pane() if _out.stdin_is_tty() else "a process without a terminal"


def _is_firstmate_name(clean: str) -> bool:
    """Whether the slot names a firstmate with nothing added: its role word, a first name, or both."""
    segments = _firstmate.segment_pattern()
    role = re.fullmatch(rf"{segments}(?:-([a-z0-9]+))?", clean) if segments else None
    tail = role.group(1) if role else clean
    return tail is None or _firstmate._names_one_chief(tail)


def _is_reserved(titles: list[str], repo_aliases: set[str], tail: str) -> bool:
    """Whether a session title ``<repo>-<host>-<tail>`` is already in the name registry."""
    return any(
        re.fullmatch(rf"{re.escape(alias)}-[a-z0-9]+-{re.escape(tail)}", title, re.IGNORECASE)
        for alias in repo_aliases
        for title in titles
    )


def requested_slug(
    name: str,
    naming_prefix: str,
    repo_aliases: set[str],
    reporter: LaunchReporter,
    *,
    custom: str = "",
    allow_name: bool = False,
    firstmate: bool = False,
) -> str | None:
    """The descriptive slug a new session of this positional NAME and ``-N`` name would carry."""
    from .. import name_registry, session_title
    from .identity import _read_launch_registry

    registry = name_registry.discover().registry
    names = name_registry.known_names(registry)
    new_name = bool(custom and allow_name and custom.lower() not in names)
    clean = _session._slot_name(name, naming_prefix)
    plain = not clean or clean.isdigit() or (firstmate and _is_firstmate_name(clean))
    if plain and not new_name:
        return None
    ends_in_custom = not custom or f"-{clean}".endswith(f"-{custom.lower()}")
    tail = clean if ends_in_custom else "-".join(filter(None, [clean, custom]))
    slug = custom if plain else tail if new_name else clean
    if not (custom or firstmate):
        if _session._is_explicit_slot(clean):
            return None
        if registry is not None and session_title.classify_positional(clean, names).kind != "label":
            return None
    if registry is None:
        return slug
    snapshot = _read_launch_registry(registry, reporter)
    titles = [str(row.get("title") or "") for row in snapshot.rows.values() if isinstance(row, dict)]
    if _is_reserved(titles, repo_aliases, tail):
        return None
    if custom or firstmate:
        return slug
    names |= snapshot.available
    names |= {token for token, row in snapshot.rows.items() if isinstance(row, dict) and row.get("kind") != "label"}
    return clean if session_title.classify_positional(clean, names).kind == "label" else None


def _refusal(what: str, slug: str, agent: str, why: str, alternative: list[str]) -> str:
    """The message a refused command prints: the same command without the slug, and the approval route."""
    return "\n".join(
        [
            f"{what}: {agent} may not put the slug {slug!r} into a session name. Nothing was reserved or changed.",
            *([why] if why else []),
            "",
            *alternative,
            "What the session works on belongs in its first task, not in its name.",
            "",
            "A slug is allowed only when the owner asked for it in their own words. Then file a task that quotes "
            "them and repeat your command with:",
            f"  {APPROVAL_OPT} <task id>",
        ]
    )


def approval_problem(config: dict, *, section: str, task: str, option: str, args: list[str], what: str) -> str:
    """Why the ``[section] approval_command`` does not approve ``what`` with ``task``, or an empty string."""
    argv = config.get(section, {}).get("approval_command")
    if not argv or not isinstance(argv, list) or not all(isinstance(word, str) and word for word in argv):
        return (
            f"{option} cannot be checked: [{section}] approval_command is not set to a list of words on this machine."
        )
    try:
        argv = [str(Path(argv[0]).expanduser()), *argv[1:]]
        done = subprocess.run(
            [*argv, "--task", task, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_APPROVAL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return f"{task} could not be checked: {type(exc).__name__}."
    if done.returncode == 0:
        return ""
    said = (done.stderr.strip() or done.stdout.strip() or f"exit {done.returncode}").splitlines()[-1]
    return f"{task} does not approve {what}: {said}"


def _record(entry: dict) -> Path:
    path = _config.get_xdg_state_home() / APPROVAL_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")
    return path


def _require(
    *,
    what: str,
    slug: str,
    agent: str,
    repo_alias: str,
    config: dict,
    approval: str,
    dry_run: bool,
    alternative: list[str],
    reporter: LaunchReporter,
) -> None:
    task = approval.strip()
    problem = (
        approval_problem(
            config, section="session_slug", task=task, option=APPROVAL_OPT, args=["--slug", slug], what="this slug"
        )
        if task
        else ""
    )
    if problem or not task:
        reporter.error("session", _refusal(what, slug, agent, problem, alternative))
        sys.exit(1)
    if dry_run:
        return
    path = _record(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "slug": slug,
            "repo": repo_alias,
            "task": task,
            "launched_by": agent,
        }
    )
    reporter.warning("session", f"slug {slug!r} approved by {task}; recorded in {path}")


def require_approval(
    *,
    engine: str,
    name: str,
    naming: _NamingRequest | None,
    project_prefix: str,
    repo_alias: str,
    config: dict,
    approval: str,
    firstmate: bool,
    remote: bool,
    dry_run: bool,
    reporter: LaunchReporter,
    agent: str | None = None,
) -> None:
    """Exit 1 when an AI session would start a session with a slug that nobody approved."""
    agent = agent or launching_agent()
    custom = (naming.custom if naming else None) or ""
    if agent is None or not (name or custom):
        return
    try:
        naming_prefix = session_naming.resolve_launch_naming(project_prefix, config).prefix
    except session_naming.HostAliasError as exc:
        if not remote:
            reporter.error("session", str(exc))
            sys.exit(1)
        naming_prefix = project_prefix.lower()
    slug = requested_slug(
        name,
        naming_prefix,
        {repo_alias.lower(), project_prefix.lower()},
        reporter,
        custom=custom,
        allow_name=bool(naming and naming.allow_name),
        firstmate=firstmate,
    )
    if slug is None:
        return
    from .. import name_registry

    if custom.lower() not in name_registry.known_names(name_registry.discover().registry):
        custom = ""
    argv = ["ai", engine, "-p", repo_alias, *(["-F"] if firstmate else []), *(["-N", custom] if custom else [])]
    title = [f"{repo_alias}-<host>" if remote else naming_prefix]
    title += [_firstmate.setting("session_name")] if firstmate else []
    _require(
        what="No session was started",
        slug=slug,
        agent=agent,
        repo_alias=repo_alias,
        config=config,
        approval=approval,
        dry_run=dry_run,
        alternative=[
            f"Launch it without the slug. The session is then called {'-'.join(title)}-{custom or '<first name>'}:",
            f"  {shlex.join(argv)}",
            "Keep your other options.",
        ],
        reporter=reporter,
    )


def require_rename_approval(
    *, old: str, new: str, stem: str, config: dict, approval: str, dry_run: bool, reporter: LaunchReporter
) -> None:
    """Exit 1 when an AI session would give a session a title with a slug that nobody approved.

    ``old`` is empty when the session is adopted into a new slot instead of renamed.
    """
    from .. import migrate_names

    before, after = migrate_names.split_title(old, stem), migrate_names.split_title(new, stem)
    if after is None or not after.label:
        return
    label = after.label
    if (before and before.label == label) or label == _firstmate.setting("session_name").casefold():
        return
    agent = launching_agent()
    if agent is None:
        return
    plain = f"{stem}-{after.tail}"
    if not old:
        advice = f"Adopt it without the slug, and keep your other options:\n  ai adopt-session {plain}"
    elif old == plain:
        advice = f"Keep the name {old}."
    else:
        advice = f"Rename it without the slug:\n  {shlex.join(['ai', 'migrate-session', old, plain])}"
    _require(
        what="Nothing was renamed" if old else "Nothing was adopted",
        slug=label,
        agent=agent,
        repo_alias=stem.rsplit("-", 1)[0],
        config=config,
        approval=approval,
        dry_run=dry_run,
        alternative=[advice],
        reporter=reporter,
    )
