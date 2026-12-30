"""Whether a checkout may become the source of the shared install without being chosen."""

from pathlib import Path


def _is_linked_worktree(project_path: Path) -> bool:
    """Whether git registers this checkout as an extra worktree of another one."""
    try:
        pointer = (project_path / ".git").read_text(encoding="utf-8")
    except OSError:
        return False
    return Path(pointer.removeprefix("gitdir:").strip()).parent.name == "worktrees"


def linked_worktree_refusal(project_path: Path) -> str | None:
    """Why a guessed source may not replace the shared install's own, else ``None``.

    The source is guessed from where this package runs or from the current directory. Inside
    a linked worktree that guess would give every session on the host unmerged code, and a
    broken command once the worktree is removed.
    """
    if not _is_linked_worktree(project_path):
        return None
    return (
        f"{project_path} is a linked git worktree, so the shared install keeps its source. "
        "To install from it anyway, set [deploy] project_path in config."
    )
