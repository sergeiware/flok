"""T3 thread launch and read-only session discovery through its CLI."""

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import portalocker

from . import config, session_model, session_registry, session_run_state
from .atomic_file import replace_file

WAIT_MESSAGE = "Wait for the user to provide instructions."


class T3Error(ValueError):
    pass


class _UnknownProject(T3Error):
    pass


def _call(arguments: list[str], *, starting: str = "", message: str | None = None):
    executable = shutil.which("t3")
    if executable is None:
        raise T3Error("T3 command not found on PATH; use --terminal to launch in the terminal")
    unclear = (
        f"T3 start outcome is unclear. Look for title {starting!r} in T3 Code before retrying; "
        "no second start was attempted. Use --terminal for a terminal launch."
    )
    try:
        result = subprocess.run(
            [executable, *arguments, *(["--json"] if arguments[0] == "thread" else [])],
            input=message,
            capture_output=True,
            text=True,
            timeout=2 if arguments[:2] in (["thread", "list"], ["thread", "show"]) else 30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise T3Error(unclear if starting else "T3 cannot be read; check its server or use --terminal") from exc
    if result.returncode:
        output = (result.stderr.strip() or result.stdout.strip()).splitlines()
        reason = output[0][:240] if output else "no output"
        if arguments[:2] == ["thread", "list"] and reason.startswith("No T3 Code project matches '"):
            raise _UnknownProject(reason)
        raise T3Error(
            f"T3 refused the command (exit {result.returncode}): {reason}. "
            + (f"Look for title {starting!r} before retrying. " if starting else "")
            + "Use --terminal to launch in the terminal."
        )
    if arguments[0] != "thread":
        return None
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise T3Error(unclear if starting else "T3 returned unreadable thread data; use --terminal") from exc


def threads(project: Path, *, add_if_missing: bool = False, include_settled: bool = False) -> list[dict]:
    try:
        result = _call(["thread", "list", "--project", str(project)])
    except _UnknownProject:
        if add_if_missing:
            _call(["project", "add", str(project)])
        return []
    if not isinstance(result, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("threadId"), str)
        or not row["threadId"]
        or not isinstance(row.get("title"), str)
        for row in result
    ):
        raise T3Error("T3 returned unreadable thread data; use --terminal")
    return [row for row in result if not row.get("archivedAt") and (include_settled or not row.get("settledAt"))]


def _projects_path() -> Path:
    return config.get_xdg_state_home() / "t3-projects.json"


def _remembered_projects() -> set[Path]:
    try:
        rows = json.loads(_projects_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    if not isinstance(rows, list) or any(not isinstance(row, str) for row in rows):
        raise ValueError("invalid project paths")
    return {Path(row) for row in rows}


def remember(project: Path) -> None:
    path = _projects_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(path.with_suffix(".lock")), mode="a", timeout=10):
            projects = _remembered_projects()
            if project.resolve() in projects:
                return
            projects.add(project.resolve())
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                json.dump(sorted(str(root) for root in projects), handle)
            replace_file(handle.name, path)
    except (OSError, ValueError, portalocker.LockException) as exc:
        raise T3Error(
            "T3 thread exists but its project could not be remembered; retry this launch or use --terminal"
        ) from exc


def discover(cfg: dict, *, launches: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    configured = any(
        isinstance(cfg.get(section), dict) and cfg[section].get("frontend") == "t3" for section in ("codex", "claude")
    )
    if not configured and not launches and shutil.which("t3") is None:
        return [], []
    config._registry_entries(cfg)
    projects = []
    found, notes = [], []
    try:
        projects.extend(_remembered_projects())
    except (OSError, ValueError):
        notes.append("T3 remembered projects cannot be read; retry launches in the missing projects to record them.")
    projects.extend(config._project_root(Path(root)) for root in cfg.get("project_registry", {}))
    projects.append(config._project_root(Path.cwd()))
    projects.extend(Path(row["t3_project"]) for row in launches or [] if row.get("t3_project"))
    projects = {os.path.normcase(str(project)): project for project in projects}
    with ThreadPoolExecutor(max_workers=4) as workers:
        pending = {
            project: workers.submit(threads, project, include_settled=True) for project in sorted(projects.values())
        }
        for project, future in pending.items():
            try:
                found.extend({**row, "project": str(project)} for row in future.result())
            except T3Error as exc:
                notes.append(f"T3 cannot be read for {project.name}: {exc}")
        shown = {}
        for row in found:
            if "worktreePath" in row:
                continue
            if row.get("settledAt"):
                row["worktreePath"] = None
            else:
                shown.setdefault(row["threadId"], workers.submit(_thread_folder, row["threadId"]))
        for row in found:
            if "worktreePath" in row:
                continue
            try:
                row["worktreePath"] = shown[row["threadId"]].result() or row["project"]
            except T3Error as exc:
                row["worktreePath"] = None
                notes.append(f"T3 folder is unknown for {row['title']}: {exc}")
    return found, notes


def _thread_folder(identifier: str) -> str | None:
    result = _call(["thread", "show", identifier])
    thread = result.get("thread") if isinstance(result, dict) else None
    if not isinstance(thread, dict) or "worktreePath" not in thread:
        raise T3Error("T3 returned unreadable thread data")
    return thread["worktreePath"]


def launch_arguments(engine: str, name: str, arguments: list[str]) -> tuple[str, list[str]]:
    policy = session_model.load_policy()
    firstmate = session_model.is_firstmate_session(name, chief_session_name=session_model.read_firstmate_session_name())
    defaults = (
        session_model.codex_launch_flags(policy, is_firstmate=firstmate, existing_args=arguments)
        if engine == "cx"
        else session_model.claude_launch_flags(policy, is_firstmate=firstmate, existing_args=arguments)
    )
    if engine == "c":
        defaults += session_model.claude_append_system_prompt_flags(arguments)
    model, effort, message = "", "", []
    args = iter([*defaults, *arguments])
    for arg in args:
        key, equal, inline = arg.partition("=")
        if key in ("--model", "-m", "--effort", "-c", "--config"):
            value = inline if equal else next(args, "")
            if not value:
                raise T3Error(f"T3 needs a value for {key}; use --terminal")
            if key in ("--model", "-m"):
                model = value
            elif key == "--effort" and engine == "c":
                effort = value
            elif engine == "cx" and value.partition("=")[0].strip() == "model_reasoning_effort":
                effort = value.partition("=")[2].strip().strip("\"'")
            else:
                raise T3Error(f"T3 cannot carry argument {key}; use --terminal")
        elif arg == "--":
            message.extend(args)
            break
        elif arg.startswith("-"):
            raise T3Error(f"T3 cannot carry argument {key}; use --terminal")
        else:
            message.append(arg)
    if not model:
        raise T3Error("T3 needs a resolved model: pass --model MODEL after the session name, or use --terminal")
    flags = ["--provider", "codex" if engine == "cx" else "claude-code", "--model", model]
    if effort:
        flags += ["--option", f"{'reasoningEffort' if engine == 'cx' else 'effort'}={effort}"]
    return " ".join(message) or WAIT_MESSAGE, flags


def start(project: Path, title: str, message: str, flags: list[str], *, worktree: bool) -> dict:
    stdin_message = message if message.startswith("-") else None
    args = ["thread", "start", str(project), "-" if stdin_message is not None else message, "--title", title, *flags]
    if worktree:
        args += ["--worktree", "HEAD", "--branch", title]
    result = _call(args, starting=title, message=stdin_message)
    if not isinstance(result, dict) or not isinstance(result.get("threadId"), str) or not result["threadId"]:
        raise T3Error(
            f"T3 start outcome is unclear. Look for title {title!r} in T3 Code before retrying; "
            "no second start was attempted. Use --terminal for a terminal launch."
        )
    return {**result, "title": title}


def public_host(cfg: dict | None = None) -> str:
    if isinstance(cfg, dict):
        t3_cfg = cfg.get("t3")
        if isinstance(t3_cfg, dict) and isinstance(t3_cfg.get("public_host"), str) and t3_cfg["public_host"].strip():
            return t3_cfg["public_host"].strip()
    env_host = os.environ.get("T3_PUBLIC_HOST", "").strip()
    if env_host:
        return env_host
    routes_env = os.environ.get("AI_HARNESS_ROOT", "").strip()
    routes_candidates = []
    if isinstance(cfg, dict) and isinstance(cfg.get("t3"), dict) and isinstance(cfg["t3"].get("routes_file"), str):
        routes_candidates.append(Path(cfg["t3"]["routes_file"]).expanduser())
    if routes_env:
        routes_candidates.append(Path(routes_env) / "config/apps-gateway/routes.toml")
    for routes in routes_candidates:
        if not routes.is_file():
            continue
        try:
            doc = tomllib.loads(routes.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        door = doc.get("t3_door")
        if isinstance(door, dict) and isinstance(door.get("host"), str) and door["host"].strip():
            return door["host"].strip()
    return ""


def session_link(title: str, cfg: dict | None = None) -> str:
    host = public_host(cfg)
    if not host or not title:
        return ""
    return f"https://{host}/s/{urllib.parse.quote(title, safe='')}"


def describe(thread: dict, cfg: dict | None = None) -> str:
    link = session_link(str(thread.get("title") or ""), cfg)
    if link:
        return f"{thread['title']} [T3] thread {thread['threadId']}; open {link}"
    return f"{thread['title']} [T3] thread {thread['threadId']}; open T3 Code and select this title."


def record_launch(name: str, project: Path, thread: dict) -> None:
    def change(doc):
        record = next((row for row in doc["sessions"] if row.get("kind") == "local" and row.get("name") == name), None)
        if record is None:
            record = session_registry._new_record(
                kind="local",
                name=name,
                relaunch_argv=[],
                cwd=str(project),
                remote=None,
                iterm2=None,
                launcher_pid=None,
            )
            doc["sessions"].append(record)
        values = {"frontend": "t3", "t3_thread_id": thread["threadId"], "t3_project": str(project), "relaunch": "never"}
        changed = any(record.get(key) != value for key, value in values.items())
        record.update(values)
        return changed

    try:
        session_registry._mutate(change, timeout=2)
    except (OSError, session_registry.RegistryError, portalocker.LockException) as exc:
        raise T3Error(
            "T3 thread exists but its launch record could not be saved; retry this launch to repair it"
        ) from exc


def reading(thread: dict) -> dict:
    identifier = thread.get("threadId")
    return {
        **thread,
        "frontend": "t3",
        "run_state": "unknown"
        if thread.get("unreadable")
        else "settled"
        if thread.get("settledAt") or thread.get("status") == "settled"
        else "running",
        "worktree": None
        if thread.get("unreadable")
        else thread["worktreePath"]
        if "worktreePath" in thread
        else thread.get("worktree") or thread.get("project"),
        "send": f't3 thread send {identifier} "text"' if identifier else "",
    }


def lookup(cfg: dict, records: list[dict]) -> tuple[list[dict], set[str], list[str]]:
    threads, notes = discover(cfg, launches=[row for row in records if row.get("frontend") == "t3"])
    joined, consumed, names = [], set(), set()
    seen = {
        session_run_state.canonical_name(row["name"])
        for row in records
        if row.get("boot_recipe") and row.get("run_state") != "exited" and row.get("frontend") != "t3"
    }
    for record in records:
        if record.get("kind") not in (None, "local", "session", "label"):
            continue
        name = record.get("title") or record.get("name") or ""
        title = record.get("title") or session_run_state.canonical_name(name)
        project = record.get("t3_project") or record.get("cwd") or (record.get("boot_recipe") or {}).get("cwd")
        if not project and record.get("repo"):
            project = str(config.projects_dir_from(cfg) / record["repo"])
        project = os.path.normcase(str(config._project_root(Path(project)))) if project else ""
        if title in seen:
            continue
        identifier = record.get("t3_thread_id")
        candidates = [
            row
            for row in threads
            if (
                row["threadId"] == identifier
                if identifier
                else row["title"] == title and os.path.normcase(row["project"]) == project
            )
        ]
        live = [row for row in candidates if not row.get("settledAt")]
        if len(live) == 1:
            consumed.update((row["project"], row["threadId"]) for row in candidates)
            candidates = live
        if len(candidates) == 1:
            seen.add(title)
            thread = candidates[0]
            consumed.add((thread["project"], thread["threadId"]))
            joined.append(reading({**thread, "name": title, "launch_name": name}))
            names.update((name, title))
        elif record.get("frontend") == "t3" or len(candidates) > 1:
            seen.add(title)
            reason = "ambiguous T3 title and project" if len(candidates) > 1 else "T3 cannot be read for this launch"
            notes.append(f"{title}: {reason}")
            joined.append(
                reading(
                    {
                        "title": title,
                        "name": title,
                        "launch_name": name,
                        "threadId": identifier,
                        "project": project,
                        "unreadable": True,
                    }
                )
            )
            names.update((name, title))
    joined.extend(
        reading({**row, "name": row["title"]}) for row in threads if (row["project"], row["threadId"]) not in consumed
    )
    return joined, names, notes
