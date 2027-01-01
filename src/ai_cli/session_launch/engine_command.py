"""Build the engine command and the generated session scripts a launch runs."""

import contextlib
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import agy_session as _agy_session
from .. import claude_connectors as _claude_connectors
from .. import codex_session as _codex_session
from .. import config as _config
from .. import direnv_setup as _direnv_setup
from .. import iterm2 as _iterm2
from .. import iterm2_restore as _iterm2_restore
from .. import launch_permissions as _launch_permissions
from .. import launch_reporter as _launch_reporter
from .. import output as _out
from .. import pi_session as _pi_session
from .. import session as _session
from .. import session_model as _session_model
from .. import session_naming as _session_naming
from .. import session_script as _session_script
from .. import tmux_ownership as _tmux_ownership
from .. import transcript_restore as _transcript_restore
from ..output import Tag, Untagged
from . import claude_resume as _claude_resume


def _bare_engine_command(
    engine: str,
    ai_name: str,
    target_root: Path,
    uuid: str | None,
    sandbox_flag: str,
    extra_args: list[str],
    resume: bool = False,
    pi_provider: str = "openai-codex",
    *,
    pi_model: str | None = None,
    session_id: str | None = None,
    agy_cmd: str | None = None,
    sandbox: bool | None = None,
    confined: bool = False,
    agy_recovery_args: tuple[str, ...] = (),
    fresh_once: bool = False,
) -> list[str]:
    """Build the argv for a bare (no-tmux) engine launch.

    Bare mode is a real session, not a degraded one: it gets the same
    ``--name``/resume treatment the tmux session script applies, so ``ai c 1``
    behaves consistently on machines where tmux is unavailable or opted out via
    ``[session] use_tmux = false``.  The tmux path's auto-resume *loop* is the
    only thing bare mode genuinely cannot offer — nothing supervises the process
    to restart it.
    """
    effective_sandbox = (sandbox_flag == "-s") if sandbox is None else sandbox
    if engine == "c":
        command = ["claude"]
        if not _is_root() and not effective_sandbox:
            command += [_launch_permissions.CLAUDE_UNLOCKED_FLAG, *_launch_permissions.CLAUDE_UNLOCKED_SETTINGS]
        policy = _session_model.load_policy()
        if policy is not None:
            command += _session_model.claude_launch_flags(
                policy,
                is_firstmate=_session_model.is_firstmate_session(
                    ai_name, chief_session_name=_session_model.read_firstmate_session_name()
                ),
                existing_args=extra_args,
            )
        command += _session_model.claude_append_system_prompt_flags(extra_args)
        from .. import claude_connectors as _claude_connectors

        command += _claude_connectors.claude_disallowed_tools_flags(ai_name, target_root, existing_args=extra_args)

        def pick() -> "Path | None":
            # Resume this session's own prior conversation by its exact transcript UUID.
            found = _claude_resume._pick_cc_resume_transcript(target_root, ai_name, Tag.LAUNCH)
            if found is None:
                lone = _claude_resume._find_lone_mismatched_cc_session(target_root, ai_name)
                if lone is not None and _claude_resume._confirm_mismatched_title_resume(ai_name, lone):
                    found = lone
            return found

        if not fresh_once:
            matched, restored = _claude_resume._pick_with_archive_restore(
                _claude_resume._cc_project_dir(target_root), pick
            )
            if matched is not None:
                session_id = _claude_resume._cc_session_id(matched)
                is_live, pid = _claude_resume._cc_session_is_live(matched)
                if is_live:
                    raise _claude_resume._LiveClaudeSessionError(ai_name, pid, matched)
                _transcript_restore.restore_session(session_id, restored)
                command += ["--resume", session_id]
        command += ["--name", ai_name]
        return command + extra_args

    if engine == "p":
        from .. import pi_adopt as _pi_adopt

        live_pids = _pi_adopt.find_live_pi_pids(target_root, session_name=ai_name)
        if live_pids:
            raise _claude_resume._LivePiSessionError(ai_name, live_pids, target_root)
        # Pi's own default provider (google) is silently unready on
        # a fresh/typical setup, so an explicit --provider is required on every
        # launch -- omitting it makes pi fail (near-)silently on every attempt.
        pi_flags = _pi_session.launch_flags(pi_provider, pi_model, extra_args=extra_args)
        resume_flags = (
            []
            if _pi_session.selects_session(extra_args)
            else ["--session-id", _pi_session.session_id_for(ai_name, target_root)]
        )
        return ["pi", *resume_flags, *pi_flags, "--name", ai_name, *extra_args]

    if engine == "cx":
        # Codex has no launch-time name option: resume the thread this session's name
        # already carries, by id (Codex's own by-name lookup skips a thread with no turn).
        extra_args = _codex_session.codex_passthrough_args(extra_args)
        own = _codex_session.exclusive_process_flags()
        perm_flags = _launch_permissions.codex_permission_flags(sandbox=effective_sandbox, extra_args=extra_args)
        if effective_sandbox and perm_flags:
            perm_flags.extend(_launch_permissions.codex_workspace_config(target_root, ai_name))
        thread = _codex_session.find_thread(ai_name)
        saved_flags = _codex_session.resume_model_flags(thread, extra_args) if thread else []
        policy = _session_model.load_policy()
        model_flags = (
            _session_model.codex_launch_flags(
                policy,
                is_firstmate=_session_model.is_firstmate_session(
                    ai_name, chief_session_name=_session_model.read_firstmate_session_name()
                ),
                existing_args=[*saved_flags, *extra_args],
            )
            if policy is not None
            else []
        )
        model_flags = [*saved_flags, *model_flags]
        if thread:
            return ["codex", *perm_flags, "resume", *own, *model_flags, thread, *extra_args]
        if resume:
            _codex_session.warn_unrestored_model(extra_args)
            return ["codex", *perm_flags, "resume", *own, *model_flags, "--last", *extra_args]
        return ["codex", *perm_flags, *own, *model_flags, *extra_args]

    effective_agy_cmd = agy_cmd if agy_cmd is not None else "agy"
    slot = session_id or f"g-{ai_name}"
    record = _config.get_xdg_state_home() / "sessions" / f"{slot}.agy.json"
    return _agy_session.launch_command(
        effective_agy_cmd,
        record,
        target_root,
        slot,
        ai_name,
        fresh=not resume,
        route="bare",
        sandbox=effective_sandbox,
        confined=confined,
        extra_args=extra_args,
        recovery_args=agy_recovery_args,
    )


def _is_root() -> bool:
    """Return True if the current process has elevated / root privileges.

    On Windows checks for Administrator via ctypes; on POSIX checks uid == 0.
    """
    if sys.platform == "win32":
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.getuid() == 0


def _engine_display_name(engine: str) -> str:
    """Return the public engine name used in launch progress output."""
    return {"c": "Claude Code", "g": "Antigravity (agy)", "p": "Pi", "cx": "Codex"}[engine]


#: Why a Windows host has no tmux to host a session: none runs, and none installs unattended.
_WINDOWS_NO_TMUX = "no tmux runs here (on Windows: install psmux, or a tmux under WSL/MSYS2/Cygwin)"


def _engine_script_from_meta(
    meta: dict,
    *,
    expected_session: str | None = None,
    restart_model: str = "",
    disallowed_tools: list[str] | None = None,
) -> str:
    """Regenerate a session's launch script from its persisted metadata.

    ``session-meta-<tmux_session>.json`` (written by the wrapper at start) carries
    every parameter ``get_engine_script`` needs, so regeneration is faithful — no
    fragile reconstruction. Shared by ``refresh-template`` and ``write-stable-script``.
    """
    probe_repo = Path(meta["probe_repo"]) if meta.get("probe_repo") else None
    _session_naming.validate_script_metadata(meta, expected_session=expected_session, probe_repo=probe_repo)
    agy_cmd = meta.get("agy_cmd")
    if meta["engine"] == "g" and not agy_cmd:
        agy_cmd = _config.load_config().get("agy", {}).get("command", "agy")
    # Resolve through the session_script module (not the name imported into main) so
    # tests patching ``ai_cli.session_script.get_engine_script`` take effect.
    return _session_script.get_engine_script(
        engine=meta["engine"],
        ai_name=meta["ai_name"],
        session=meta["session"],
        prefix=meta["prefix"],
        project_prefix=meta["project_prefix"],
        session_id_uuid=meta.get("session_id_uuid") or None,
        sandbox=meta.get("sandbox", False),
        worktree_dir=meta.get("worktree_dir") or None,
        notify=meta.get("notify", False),
        is_remote=meta.get("is_remote", False),
        project_name=meta.get("project_name", ""),
        iterm2_slot=meta.get("iterm2_slot") or None,
        iterm2_cfg=meta.get("iterm2_cfg") or None,
        agy_cmd=agy_cmd,
        agy_args=meta.get("agy_args"),
        agy_confined=bool(meta.get("agy_confined", False)),
        claude_args=meta.get("claude_args"),
        restart_model=restart_model,
        codex_args=meta.get("codex_args"),
        codex_headless=bool(meta.get("codex_headless", False)),
        pi_provider=meta.get("pi_provider", "openai-codex"),
        pi_model=meta.get("pi_model") or None,
        pi_args=meta.get("pi_args"),
        launch_log_path=meta.get("launch_log_path") or None,
        probe=meta.get("probe", False),
        probe_repo=probe_repo,
        launcher_record={key: meta[key] for key in ("launcher",) if key in meta},
        disallowed_tools=disallowed_tools,
    )


_RUNNING_FILES_REFUSE_REPLACE = os.name == "nt"


def _write_launch_script_if_changed(script_path: Path, script: str) -> bool:
    """Write a session launch script, leaving it alone when it is already current.

    The script's mtime is the hot-reload signal every running wrapper polls, so an
    unconditional rewrite makes every live session ``exec`` a reload even when the
    regenerated bytes are identical. Returns True if the file changed.
    """
    from ..restart_programs import record_program

    script_path.parent.mkdir(parents=True, exist_ok=True)
    record_program(script_path, script)
    try:
        if script_path.read_text(encoding="utf-8") == script and (
            os.name == "nt" or script_path.stat().st_mode & 0o777 == 0o700
        ):
            return False
    except OSError:
        pass
    # Replaced, never rewritten in place: the supervisor is executing this
    # file, and bash and zsh read a running script incrementally, so truncating the same
    # inode made it resume at its old byte offset inside the new text. A rename leaves the
    # running shell on the old inode; the next exec opens the new one.
    temporary = script_path.with_name(f".{script_path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(script, encoding="utf-8", newline="\n")
        temporary.chmod(0o700)
        try:
            temporary.replace(script_path)
        except PermissionError:
            if not _RUNNING_FILES_REFUSE_REPLACE:
                raise
            aside = script_path.with_name(f".{script_path.name}.{os.getpid()}.old")
            script_path.replace(aside)
            temporary.replace(script_path)
            with contextlib.suppress(OSError):
                aside.unlink()
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _discard_script_of_killed_session(script_path: Path, identity: Any, tmux_cmd: Any) -> None:
    """Kill the session a failed launch created, and delete its stable script only if it died.

    The script is the command of that session's pane. While the session may still be alive,
    its pane may still start or restart on the script, so the file stays (a Windows host,
    2026-12-09: a deleted ``c-myrepo-tst-1.sh`` left a relaunch looping on "No such file or
    directory"). A leftover script is harmless: every launch rewrites it.
    """
    if tmux_cmd:
        killed = _tmux_ownership.kill_owned_tmux_session(identity, tmux_command=tmux_cmd)
    else:
        killed = _tmux_ownership.kill_owned_tmux_session(identity)
    if killed:
        script_path.unlink(missing_ok=True)


#: Environment carried into a tmux pane. Panes inherit from the long-lived tmux
#: SERVER, not from the process running ``new-session``, so a server started
#: before this launch would otherwise hand the pane a stale environment.
#: FM_HOME and AI_SESSION_ROLE carry a firstmate launch (``ai c -F``) into its pane;
#: both are forwarded only when set, so an ordinary launch is unchanged.
#: AI_CLI_SKIP_DIRENV reaches the child body's .envrc approval the same way, so the
#: documented bypass holds on a tmux server started before it was set.
_TMUX_FORWARDED_VARS = (
    "PATH",
    "XDG_STATE_HOME",
    "LC_TERMINAL",
    "TERM_PROGRAM",
    "FM_HOME",
    "AI_SESSION_ROLE",
    _direnv_setup.BYPASS_ENV,
)


_LAUNCH_REASON_VAR = _iterm2_restore.LAUNCH_REASON_VAR


def build_tmux_env_flags(env: "Mapping[str, str]", *, launch_reason: str = "") -> list[str]:
    """Return the ``-e VAR=VALUE`` flags to pass to ``tmux new-session``.

    ``XDG_STATE_HOME`` is always emitted, and always as an ABSOLUTE path.

    Both halves matter and they pull in opposite directions. Emitting it
    unconditionally is what clears a stale value inherited from a pre-existing
    tmux server. Emitting it *empty* is what put Claude Code's install lock into
    every session's working directory: CC resolves its state base as
    ``XDG_STATE_HOME ?? <home>/.local/state``, and ``??`` falls back only on
    null/undefined — not on ``""`` — so an empty value survives and
    ``join("", "claude", "locks")`` stays RELATIVE. One such lock was swept into
    git and shipped to every clone of this public package, carrying its machine's
    absolute home path, after which ``git pull`` refused to overwrite the
    untracked copy. Normalising an empty value to the documented default
    satisfies both requirements at once.

    Normalising HERE, rather than only in a shell profile, is what closes the
    case: the pane runs the session script non-interactively, so no rc file is
    sourced inside it and this flag is the pane's only channel. A profile-level
    fix also cannot reach ``ai c`` invoked from a login or non-interactive shell,
    where the inherited value is still ``""``.

    The other variables are forwarded only when non-empty, since none of them has
    a meaningful empty value and an empty ``PATH`` would be actively harmful.

    ``AI_CLI_LAUNCH_REASON`` is ``launch_reason``, the reason the relaunch that started
    this launch gave it, and never a value read from ``env``: a shell or agent inside a
    session relaunched after a reboot still carries that session's reason, and a new
    session must not inherit it. It is always emitted, empty when there is none, so a
    value left in a tmux server's global environment reaches no session either.
    ``AI_CLI_CLAUDE_CONNECTORS`` is always emitted for that last reason too.
    """
    flags: list[str] = []
    for var in _TMUX_FORWARDED_VARS:
        value = env.get(var)
        if var == "XDG_STATE_HOME":
            value = value or str(Path.home() / ".local" / "state")
        if var == "LC_TERMINAL" and not _iterm2._is_iterm2(env):
            term_program = env.get("TERM_PROGRAM", "")
            if value and value != "iTerm2":
                flags += ["-e", f"LC_TERMINAL={value}"]
            elif (
                value == "iTerm2"
                or env.get("WT_SESSION")
                or (term_program and term_program not in _iterm2._MULTIPLEXER_TERM_PROGRAMS)
                or (term_program in _iterm2._MULTIPLEXER_TERM_PROGRAMS and "LC_TERMINAL" in env)
            ):
                flags += ["-e", "LC_TERMINAL="]
            continue
        if value:
            flags += ["-e", f"{var}={value}"]
    flags += ["-e", f"{_LAUNCH_REASON_VAR}={launch_reason}"]
    override = _claude_connectors.OVERRIDE_VAR
    flags += ["-e", f"{override}={env.get(override, '')}"]
    return flags


def _print_agy_tmux_launch(
    record: Path,
    cwd: Path,
    target: str,
    title: str,
    command: str,
    *,
    sandbox: bool = False,
    confined: bool = False,
    extra_args: Sequence[str] = (),
) -> None:
    argv = _agy_session.launch_command(
        command,
        record,
        cwd,
        target,
        title,
        fresh=False,
        route="paired-host-tmux" if target.startswith("g-r-") else "local-tmux",
        sandbox=sandbox,
        confined=confined,
        extra_args=extra_args,
    )
    _out.raw(Untagged.SHELL_COMMAND, _agy_session.tmux_launch_line(target, cwd, argv))


def _print_launch_plan(
    *,
    engine: str,
    session_id: str,
    ai_name: str,
    bare: bool,
    remote: bool,
    worktree_enabled: bool,
    sandbox: bool,
    extra_args: "list[str]",
    probe: bool = False,
    agy_command: str = "agy",
    confined: bool = False,
    permissions: "_launch_permissions.LaunchPermissions | None" = None,
    print_agy_tmux_launch: Callable,
) -> None:
    """Report what a launch would do, having done none of it.

    Deliberately reports the RESOLVED values, not the requested ones: the session
    index, the tmux-vs-bare decision after config and the tmux preflight, and the
    worktree path. Those are the answers a dry run is asked for, and none of them
    is visible from the command line alone.
    """
    with _launch_reporter.active().phase("worktree", "looking up the session worktree") as lookup:
        repo_root = _session.detect_repo_root()
        slot = _session.session_worktree_slot(Path(repo_root), ai_name, probe=probe) if repo_root else None
        worktree = str(slot[0]) if worktree_enabled and slot else None
        branch = slot[1] if worktree and slot else "n/a"
        reused = None
        if worktree and repo_root:
            with contextlib.suppress(OSError, RuntimeError):
                reused = _session._registered_worktree_at(
                    Path(worktree), _session.registered_worktrees(Path(repo_root))
                )
            if reused is not None:
                branch = f"{_session._current_branch(reused) or 'detached HEAD'}   (reused worktree keeps its branch)"
        lookup.outcome("registered worktree found" if reused is not None else "no registered worktree")
    lines = [
        "dry run -- nothing was created, started, or reaped.",
        f"  engine     {_engine_display_name(engine)}",
        f"  mode       {'remote' if remote else 'local'}, {'bare' if bare else 'tmux'}",
        f"  session    {ai_name}   (tmux target: {session_id})",
        f"  worktree   {worktree or 'disabled for this launch'}",
        f"  branch     {branch}",
        *(permissions.plan_lines() if permissions is not None else []),
        f"  sandbox    {'on' if sandbox else 'off'}",
    ]
    if extra_args:
        lines.append(f"  engine args {' '.join(extra_args)}")
    _out.emit(Tag.PLAN, "plan", "\n".join(lines))
    if engine == "g" and not bare:
        with _config.inspection_only():
            record = _config.get_xdg_state_home() / "sessions" / f"{session_id}.agy.json"
        cwd = Path(worktree).resolve() if worktree else Path.cwd()
        try:
            conversation = _agy_session.bound_slot_conversation(record, cwd, session_id)
        except (OSError, ValueError):
            conversation = None
        if conversation is not None:
            print_agy_tmux_launch(
                record,
                cwd,
                session_id,
                ai_name,
                agy_command,
                sandbox=sandbox,
                confined=confined,
                extra_args=extra_args,
            )
