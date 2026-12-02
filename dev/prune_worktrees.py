#!/usr/bin/env python3
"""List, and optionally remove, a repository's finished git worktrees.

A worktree is finished when all of these hold:

- every commit on it is upstream: its HEAD is reachable from the upstream
  branch, or each commit landed there under a new SHA (``git cherry`` lists
  none as missing);
- it has no changes and no untracked files (``node_modules`` symlinks aside);
- its ignored files are only ones a build or install recreates, since
  removing a worktree deletes them too;
- no running process has its working directory inside it;
- neither its HEAD nor any of its files changed within the quiet window.

The default is a dry run that only prints the table. ``--apply`` removes the
finished worktrees with ``git worktree remove`` and keeps their branches, so
every commit stays reachable. The main checkout is never touched.

Usage:
  dev/prune_worktrees.py [--repo PATH] [--upstream REF] [--under DIR]
                         [--quiet-hours N] [--protect PATH]... [--apply]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# Untracked symlinks that link a worktree to the main checkout's dependencies.
SCAFFOLD_LINKS = ("node_modules", "web/node_modules")
# Directories the quiet-window file scan skips: dependencies and tool caches.
SKIPPED_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache"}
# Ignored files a build or install recreates; any other ignored file keeps the worktree.
REBUILDABLE_NAMES = {*SKIPPED_DIRS, ".pytest_cache", ".pyrefly_cache"}
REBUILDABLE_SUFFIXES = (".pyc", ".egg-info")
REBUILDABLE_PATHS = {"omnigent/server/static/web-ui", "omnigent/_build_info.py"}


@dataclass
class Worktree:
    """One linked worktree and why it can or can't be removed."""

    path: Path
    branch: str
    head: str
    reasons: list[str]
    size_kb: int = 0

    @property
    def finished(self) -> bool:
        return not self.reasons


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run git without taking optional locks, so a dry run never rewrites the index."""
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def linked_worktrees(repo: Path) -> list[tuple[Path, str, str]]:
    """``(path, branch, head)`` for each linked worktree, main checkout excluded."""
    listing = git("worktree", "list", "--porcelain", cwd=repo)
    if listing.returncode != 0:
        sys.exit(f"git worktree list failed: {listing.stderr.strip()}")
    entries: list[tuple[Path, str, str]] = []
    path, branch, head = None, "(detached)", ""
    for line in [*listing.stdout.splitlines(), ""]:
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line.startswith("HEAD "):
            head = line.removeprefix("HEAD ")
        elif line.startswith("branch "):
            branch = line.removeprefix("branch refs/heads/")
        elif not line and path is not None:
            entries.append((path, branch, head))
            path, branch, head = None, "(detached)", ""
    # The first entry is the main checkout.
    return entries[1:]


def process_cwds() -> list[str] | None:
    """Working directories of this machine's processes, or ``None`` without /proc."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    cwds = []
    for entry in proc.iterdir():
        if entry.name.isdigit():
            try:
                cwds.append(os.readlink(entry / "cwd"))
            except OSError:
                continue
    return cwds


def changed_within(path: Path, since: float) -> bool:
    """Whether any file in *path*, outside dependency and cache folders, changed after *since*."""
    for root, dirs, files in os.walk(path):
        dirs[:] = [name for name in dirs if name not in SKIPPED_DIRS]
        for name in files:
            try:
                if os.lstat(os.path.join(root, name)).st_mtime > since:
                    return True
            except OSError:
                continue
    return False


def head_changed_within(path: Path, since: float) -> bool:
    """Whether the worktree's HEAD moved after *since*, judged by its git dir's files."""
    result = git("rev-parse", "--absolute-git-dir", cwd=path)
    git_dir = Path(result.stdout.strip())
    for name in ("HEAD", "logs/HEAD"):
        try:
            if (git_dir / name).stat().st_mtime > since:
                return True
        except OSError:
            continue
    return False


def unlanded_commits(repo: Path, head: str, upstream: str) -> int:
    """How many of the worktree's commits are missing upstream, by content."""
    reachable = git("merge-base", "--is-ancestor", head, upstream, cwd=repo)
    if reachable.returncode == 0:
        return 0
    cherry = git("cherry", upstream, head, cwd=repo)
    if cherry.returncode != 0:
        return -1
    return sum(1 for line in cherry.stdout.splitlines() if line.startswith("+"))


def local_changes(path: Path) -> list[str]:
    """Uncommitted changes and untracked files, ignoring the dependency symlinks."""
    status = git("status", "--porcelain", "--untracked-files=all", cwd=path)
    if status.returncode != 0:
        return [f"git status failed: {status.stderr.strip()}"]
    changes = []
    for line in status.stdout.splitlines():
        name = line[3:]
        if line.startswith("?? ") and name in SCAFFOLD_LINKS and (path / name).is_symlink():
            continue
        changes.append(line)
    return changes


def ignored_files(path: Path) -> list[str]:
    """Ignored files and folders that removing the worktree would lose for good."""
    status = git(
        "status", "--porcelain", "--ignored=matching", "--untracked-files=normal", cwd=path
    )
    if status.returncode != 0:
        return [f"git status failed: {status.stderr.strip()}"]
    kept = []
    for line in status.stdout.splitlines():
        if not line.startswith("!! "):
            continue
        name = line[3:].rstrip("/")
        parts = name.split("/")
        if (
            name in REBUILDABLE_PATHS
            or any(part in REBUILDABLE_NAMES for part in parts)
            or name.endswith(REBUILDABLE_SUFFIXES)
        ):
            continue
        kept.append(name)
    return kept


def inspect(
    repo: Path,
    entry: tuple[Path, str, str],
    *,
    upstream: str,
    cwds: list[str] | None,
    quiet_since: float,
) -> Worktree:
    """Check one worktree against every rule in the module docstring."""
    path, branch, head = entry
    worktree = Worktree(path=path, branch=branch, head=head, reasons=[])
    if not path.is_dir():
        worktree.reasons.append("missing directory (git worktree prune clears it)")
        return worktree
    missing = unlanded_commits(repo, head, upstream)
    if missing:
        worktree.reasons.append(
            "could not compare with upstream" if missing < 0 else f"{missing} commits not upstream"
        )
    changes = local_changes(path)
    if changes:
        worktree.reasons.append(f"{len(changes)} local changes")
    ignored = ignored_files(path)
    if ignored:
        more = f" and {len(ignored) - 3} more" if len(ignored) > 3 else ""
        worktree.reasons.append(f"ignored files {', '.join(ignored[:3])}{more}")
    if cwds is None:
        worktree.reasons.append("no /proc to check for processes using it")
    elif any(cwd == str(path) or cwd.startswith(f"{path}{os.sep}") for cwd in cwds):
        worktree.reasons.append("a process is working in it")
    if head_changed_within(path, quiet_since):
        worktree.reasons.append("HEAD moved within the quiet window")
    elif not worktree.reasons and changed_within(path, quiet_since):
        worktree.reasons.append("files changed within the quiet window")
    return worktree


def remove(repo: Path, worktree: Worktree) -> str | None:
    """Remove one finished worktree, keeping its branch; return an error, or ``None``."""
    for name in SCAFFOLD_LINKS:
        link = worktree.path / name
        # Unlinking first keeps the removal from ever reaching the main checkout's files.
        if link.is_symlink():
            link.unlink()
    result = git("worktree", "remove", str(worktree.path), cwd=repo)
    if result.returncode == 0:
        return None
    return result.stderr.strip() or "git worktree remove failed"


def disk_kb(path: Path) -> int:
    result = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True, check=False)
    try:
        return int(result.stdout.split()[0])
    except (IndexError, ValueError):
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="any checkout of the repo")
    parser.add_argument(
        "--upstream",
        help="branch every commit must be on (default: the main checkout's upstream)",
    )
    parser.add_argument("--under", type=Path, help="only consider worktrees inside this folder")
    parser.add_argument("--quiet-hours", type=float, default=24.0, help="default: 24")
    parser.add_argument(
        "--protect", type=Path, action="append", default=[], help="never touch this path"
    )
    parser.add_argument("--apply", action="store_true", help="remove the finished worktrees")
    args = parser.parse_args(argv)

    common = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=args.repo)
    if common.returncode != 0:
        sys.exit(f"{args.repo} is not in a git repository")
    repo = Path(common.stdout.strip()).parent
    upstream = args.upstream
    if not upstream:
        tracking = git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=repo)
        if tracking.returncode != 0:
            sys.exit("the main checkout has no upstream branch; pass --upstream")
        upstream = tracking.stdout.strip()
    protected = [path.resolve() for path in args.protect]
    under = args.under.resolve() if args.under else None
    cwds = process_cwds()
    quiet_since = time.time() - args.quiet_hours * 3600

    worktrees = []
    for entry in linked_worktrees(repo):
        path = entry[0].resolve()
        if under is not None and under not in path.parents:
            continue
        if any(path == item or item in path.parents for item in protected):
            continue
        worktrees.append(
            inspect(repo, entry, upstream=upstream, cwds=cwds, quiet_since=quiet_since)
        )

    finished = [worktree for worktree in worktrees if worktree.finished]
    for worktree in finished:
        worktree.size_kb = disk_kb(worktree.path)
    print(f"upstream {upstream}; quiet window {args.quiet_hours:g} h")
    for worktree in worktrees:
        verdict = "finished" if worktree.finished else "keep: " + "; ".join(worktree.reasons)
        print(f"{worktree.path}\t{worktree.branch}\t{worktree.head[:12]}\t{verdict}")
    total_gb = sum(worktree.size_kb for worktree in finished) / 1024 / 1024
    print(f"{len(finished)} of {len(worktrees)} finished, {total_gb:.1f} GB")
    if not args.apply:
        print("dry run: pass --apply to remove the finished worktrees (branches are kept)")
        return 0
    failures = 0
    for worktree in finished:
        error = remove(repo, worktree)
        if error:
            failures += 1
            print(f"FAILED {worktree.path}: {error}")
        else:
            print(f"removed {worktree.path} (branch {worktree.branch} kept)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
