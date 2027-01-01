"""The ``ai ls`` listing: tmux sessions, then live T3 threads."""

import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config as _config
from . import output as _out
from . import tmux_binary
from .output import Tag
from .session import _AI_SESSION_RE
from .session_cli import attach as _session_attach
from .session_launch import claude_resume as _claude_resume
from .session_launch import terminal as _terminal


def _live_t3_threads() -> tuple[dict, dict[str, dict]]:
    from . import t3

    cfg = _config.load_config()
    threads, notes = t3.discover(cfg)
    for note in notes:
        _out.warning(Tag.SESSIONS, "list", note)
    return cfg, {row["threadId"]: row for row in threads if not row.get("settledAt")}


def _do_ls(show_all: bool) -> None:
    from . import t3

    cfg, t3_threads = _live_t3_threads()
    sockets = tmux_binary.discover_sockets()
    any_server_ok = False
    first_error: tuple[str, int, object] | None = None
    sessions_by_name: dict[str, int] = {}
    session_sockets: dict[str, list[str]] = {}
    for sock in sockets:
        try:
            argv = tmux_binary.argv_for_socket(sock, "list-sessions", "-F", "#{session_name} #{session_activity}")
        except tmux_binary.TmuxBinaryMissing as exc:
            _out.emit(Tag.SESSIONS, "list", str(exc), err=True)
            sys.exit(1)
        try:
            res = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            _out.emit(Tag.SESSIONS, "list", f"tmux executable not found: {argv[0]}", err=True)
            sys.exit(1)
        if res.returncode != 0:
            stderr = getattr(res, "stderr", None)
            if not (res.returncode == 1 and tmux_binary.is_no_server_error(stderr)) and first_error is None:
                first_error = (argv[0], res.returncode, stderr)
            continue
        any_server_ok = True
        for line in res.stdout.strip().splitlines():
            if not line:
                continue
            parts = line.split()
            name = parts[0]
            try:
                activity = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                activity = 0
            if not show_all and not _AI_SESSION_RE.match(name):
                continue
            session_sockets.setdefault(name, []).append(sock)
            if name not in sessions_by_name or activity > sessions_by_name[name]:
                sessions_by_name[name] = activity
    if not any_server_ok and (first_error is not None or not t3_threads):
        if first_error is not None:
            err_bin, err_code, err_stderr = first_error
            detail = tmux_binary.stderr_text(err_stderr) or f"exit status {err_code}"
            resolved = tmux_binary.which() or err_bin
            _out.emit(
                Tag.SESSIONS,
                "list",
                f"tmux ({resolved}) failed: {detail}. "
                "If another tmux build started the running server, set [tmux] binary in config.toml.",
                err=True,
            )
            sys.exit(1)
        _out.emit(Tag.SESSIONS, "list", "No tmux sessions found (is tmux running?)", err=True)
        sys.exit(0)

    now = int(time.time())
    sessions = list(sessions_by_name.items())

    if not sessions and not t3_threads:
        msg = (
            "No tmux sessions found." if show_all else "No ai-cli sessions found. Use --all to show all tmux sessions."
        )
        _out.emit(Tag.SESSIONS, "list", msg)
        sys.exit(0)

    sessions.sort(key=lambda x: x[1], reverse=True)

    def _human_age(ts: int) -> str:
        delta = now - ts
        if delta < 60:
            return f"{delta}s"
        if delta < 3600:
            return f"{delta // 60}m"
        if delta < 86400:
            return f"{delta // 3600}h"
        return f"{delta // 86400}d"

    def _project_from_session(name: str) -> str:
        """Extract project prefix from a provider session name."""
        parts = name.split("-")
        if len(parts) >= 3 and parts[0] in ("c", "g", "p", "cx"):
            start = 2 if parts[1] == "r" else 1
            return "-".join(parts[start:-1]) if len(parts) > start + 1 else parts[start]
        return name

    fzf = shutil.which("fzf")

    file_clients = {
        name: _session_attach._g_session_client_from_files(name) for name, _ in sessions if name.startswith("g-")
    }
    live_pane_clients: dict[str, str | None] = (
        _session_attach._probe_all_g_session_clients_from_tmux(sockets)
        if any(client is None for client in file_clients.values())
        else {}
    )

    def _client_tag(name: str) -> str:
        if not name.startswith("g-"):
            return ""
        client = file_clients.get(name)
        if client is None:
            client = live_pane_clients.get(name)
        if client == "agy":
            return " [agy]"
        if client == "gemini":
            return " [legacy gemini]"
        return ""

    if fzf:
        lines = [
            f"{name}\t{_project_from_session(name)}{_client_tag(name)}\t{_human_age(activity)}"
            for name, activity in sessions
        ]
        t3_lines = {
            f"{row['title']}\t{Path(row['project']).name} [T3]\t{identifier}": row
            for identifier, row in t3_threads.items()
        }
        lines += t3_lines
        result = subprocess.run(
            [
                fzf,
                "--ansi",
                "--reverse",
                "--prompt=session> ",
                "--delimiter=\t",
                "--with-nth=1,2,3",
                "--preview-window=hidden",
            ],
            input="\n".join(lines),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            sys.exit(0)
        if chosen := t3_lines.get(result.stdout.strip()):
            _out.emit(Tag.SESSIONS, "list", t3.describe(chosen, cfg))
            sys.exit(0)
        selected = result.stdout.strip().split("\t")[0]
        matched = session_sockets.get(selected, [tmux_binary.DEFAULT_SOCKET])
        if len(matched) > 1:
            names = ", ".join(matched)
            _out.emit(
                Tag.ATTACH,
                "attach",
                f"Session '{selected}' exists on multiple tmux sockets ({names}). "
                f"Attach explicitly with: tmux -L <socket> attach-session -t {selected}",
                err=True,
            )
            sys.exit(1)
        selected_socket = None if matched[0] == tmux_binary.DEFAULT_SOCKET else matched[0]
        if selected_socket:
            _claude_resume._resume_suspended_panes(selected, socket=selected_socket)
            _terminal._attach_terminal(selected, socket=selected_socket)
        else:
            _claude_resume._resume_suspended_panes(selected)
            _terminal._attach_terminal(selected)
    else:
        for i, (name, activity) in enumerate(sessions, 1):
            project = _project_from_session(name)
            project_label = f"  ({project})" if project != name else ""
            _out.emit(
                Tag.SESSIONS, "list", f"  {i}. {name}{project_label}{_client_tag(name)}  {_human_age(activity)} ago"
            )
        for i, row in enumerate(t3_threads.values(), len(sessions) + 1):
            reach = t3.session_link(row["title"], cfg) or f't3 thread send {row["threadId"]} "text"'
            _out.emit(Tag.SESSIONS, "list", f"  {i}. {row['title']}  ({Path(row['project']).name}) [T3]  {reach}")
        _out.emit(Tag.SESSIONS, "list", "\nTo attach: ai attach <name>")
        _out.emit(Tag.SESSIONS, "list", "Install fzf for an interactive picker.", err=True)
        sys.exit(0)
