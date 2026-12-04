"""Resolve Git write roots for a host-approved linked worktree."""

import os
from pathlib import Path

WORKTREE_REPOSITORY_ENV = "OMNIGENT_CODEX_WRITABLE_WORKTREE_REPOSITORY"


def codex_worktree_args(workspace: Path) -> tuple[str, ...]:
    """Grant Git write roots only for a registered worktree of the approved repository."""
    configured = os.environ.get(WORKTREE_REPOSITORY_ENV)
    if not configured:
        return ()
    try:
        repository = Path(configured)
        if not repository.is_absolute():
            return ()
        repository = repository.resolve(strict=True)
        workspace = workspace.resolve(strict=True)
        if workspace.parent != repository.with_name(repository.name + "-worktrees"):
            return ()
        common = repository / ".git"
        gitfile = workspace / ".git"
        if common.is_symlink() or gitfile.is_symlink():
            return ()
        prefix, separator, target = gitfile.read_text(encoding="utf-8").strip().partition(": ")
        if prefix != "gitdir" or not separator:
            return ()
        gitdir = (workspace / target).resolve(strict=True)
        if gitdir != common / "worktrees" / workspace.name:
            return ()
        backlink = (gitdir / "gitdir").read_text(encoding="utf-8").strip()
        if (gitdir / backlink).resolve(strict=True) != gitfile:
            return ()
        common_pointer = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        if (gitdir / common_pointer).resolve(strict=True) != common:
            return ()
        roots = (gitdir, common / "objects", common / "refs", common / "logs")
        if any(not root.is_dir() or root.resolve(strict=True) != root for root in roots):
            return ()
    except (OSError, ValueError, RuntimeError):
        return ()
    return tuple(arg for root in roots for arg in ("--add-dir", str(root)))
