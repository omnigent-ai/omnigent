"""Remove finished git worktrees under the roots a host's owner chose, and prune dead ones.

Opt-in through the host's ``config.yaml``::

    maintenance:
      worktree_roots: ["~/omnigent-worktrees"]
      worktree_idle_days: 3   # optional

A worktree directly under a root is removed only when nothing in it can be lost: it is
an unlocked linked worktree, ``git status`` is clean, its HEAD is on a remote-tracking
branch, git hasn't touched it for the idle period, no process runs from it, and no other
checkout links into it or imports from it. Every other worktree is kept and logged with
the reason. Branches are never deleted.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from omnigent.host.git_worktree import WorktreeError, _main_repo_for_worktree, _run_git

_logger = logging.getLogger(__name__)

DEFAULT_IDLE_DAYS = 3.0
# The janitor runs on many host events; this stage looks at most once an hour.
CLEANUP_INTERVAL_S = 3600.0
_last_run_at: float | None = None


@dataclass(frozen=True)
class WorktreeCleanupConfig:
    """Where finished worktrees may be removed, and how long one must sit unused first."""

    roots: tuple[Path, ...]
    idle_s: float


@dataclass
class CleanupResult:
    removed: list[str] = field(default_factory=list)
    # Worktree path -> why it was kept.
    kept: dict[str, str] = field(default_factory=dict)
    pruned_repos: list[str] = field(default_factory=list)


def load_cleanup_config(path: Path | None = None) -> WorktreeCleanupConfig | None:
    """The ``maintenance`` settings, or ``None`` when no roots are set or they're unusable."""
    import yaml

    from omnigent.config import global_config_path

    path = global_config_path() if path is None else path
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return None
    except (OSError, yaml.YAMLError):
        _logger.warning("Worktree clean-up is off: %s can't be read", path, exc_info=True)
        return None
    section = raw.get("maintenance") if isinstance(raw, dict) else None
    if section is None:
        return None
    roots = section.get("worktree_roots") if isinstance(section, dict) else None
    idle_days = (
        section.get("worktree_idle_days", DEFAULT_IDLE_DAYS) if isinstance(section, dict) else None
    )
    if roots is None and isinstance(section, dict):
        return None
    if (
        not isinstance(roots, list)
        or not all(isinstance(root, str) and root.strip() for root in roots)
        or isinstance(idle_days, bool)
        or not isinstance(idle_days, int | float)
        or idle_days < 1
    ):
        _logger.warning(
            "Worktree clean-up is off: maintenance.worktree_roots must be a list of paths "
            "and maintenance.worktree_idle_days a number of days, at least 1"
        )
        return None
    resolved = tuple(Path(root).expanduser().resolve() for root in roots)
    if any(root == Path.home().resolve() or root == Path(root.anchor) for root in resolved):
        _logger.warning("Worktree clean-up is off: a worktree root can't be home or /")
        return None
    return WorktreeCleanupConfig(roots=resolved, idle_s=float(idle_days) * 86400)


def _process_paths() -> set[Path]:
    """Paths live processes run from: their cwd, executable and absolute arguments (Linux only)."""
    paths: set[Path] = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return paths
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        for link in ("cwd", "exe"):
            try:
                paths.add(Path(os.readlink(entry / link)))
            except OSError:
                continue
        try:
            arguments = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        paths.update(Path(os.fsdecode(arg)) for arg in arguments if arg.startswith(b"/"))
    return paths


def _editable_sources(venv: Path) -> set[Path]:
    """Source checkouts a virtualenv imports from: editable installs and ``.pth`` paths."""
    sources: set[Path] = set()
    for site_packages in venv.glob("lib/python*/site-packages"):
        for record in site_packages.glob("*.dist-info/direct_url.json"):
            try:
                info = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            url = info.get("url") if isinstance(info, dict) else None
            if isinstance(url, str) and url.startswith("file://"):
                sources.add(Path(unquote(urlparse(url).path)))
        for pth in site_packages.glob("*.pth"):
            try:
                lines = pth.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            sources.update(Path(line.strip()) for line in lines if line.startswith("/"))
    return sources


def _link_targets(checkout: Path) -> set[Path]:
    """Where *checkout*'s ignored symlinks point, and where its virtualenvs import from.

    Agents share one ``.venv`` or ``node_modules`` between worktrees by linking it, and
    a virtualenv's editable install keeps importing from the checkout it was made in.
    """
    targets: set[Path] = set()
    listing = _git_out(
        ["--no-optional-locks", "status", "--porcelain", "-z", "--ignored"], checkout
    )
    for record in (listing or "").split("\0"):
        if not record.startswith("!! "):
            continue
        entry = checkout / record[3:].rstrip("/")
        entries = [entry]
        if entry.is_dir() and not entry.is_symlink():
            if (entry / "pyvenv.cfg").is_file():
                targets |= _editable_sources(entry)
            # A node_modules folder of per-package links.
            with contextlib.suppress(OSError):
                entries.extend(entry.iterdir())
        for candidate in entries:
            if candidate.is_symlink():
                with contextlib.suppress(OSError):
                    targets.add(candidate.resolve())
    return targets


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _last_touched(worktree: Path, git_dir: Path) -> float:
    candidates = [worktree, git_dir / "index", git_dir / "HEAD", git_dir / "logs" / "HEAD"]
    times = []
    for candidate in candidates:
        try:
            times.append(candidate.stat().st_mtime)
        except OSError:
            continue
    return max(times, default=time.time())


# Reads use `--no-optional-locks`: a plain `git status` may rewrite the index, which would
# reset the idle clock and contend with an agent's own git commands.
def _git_out(args: list[str], cwd: Path) -> str | None:
    result = _run_git(args, cwd=str(cwd))
    return result.stdout if result.returncode == 0 else None


def _keep_reason(
    worktree: Path, config: WorktreeCleanupConfig, now: float, busy: Iterable[Path]
) -> tuple[str | None, str | None]:
    """Why *worktree* must stay, or ``None``; and its main repository when known."""
    if not (worktree / ".git").is_file():
        return "not a linked worktree", None
    if any(_inside(path, worktree) for path in busy):
        return "a process is running inside it", None
    try:
        main_repo = _main_repo_for_worktree(str(worktree))
    except WorktreeError:
        return "not part of a readable git repository", None
    top = _git_out(["rev-parse", "--show-toplevel"], worktree)
    git_dir = _git_out(["rev-parse", "--absolute-git-dir"], worktree)
    if top is None or git_dir is None or Path(top.strip()).resolve() != worktree:
        return "not a worktree root", main_repo
    if (Path(git_dir.strip()) / "locked").exists():
        return "locked", main_repo
    idle_s = now - _last_touched(worktree, Path(git_dir.strip()))
    if idle_s < config.idle_s:
        days = config.idle_s / 86400
        return f"used in the last {days:g} day{'' if days == 1 else 's'}", main_repo
    status = _git_out(["--no-optional-locks", "status", "--porcelain"], worktree)
    if status is None or status.strip():
        return "uncommitted or untracked changes", main_repo
    remote = _git_out(["branch", "-r", "--contains", "HEAD"], worktree)
    if not remote or not remote.strip():
        return "its commits aren't on any remote branch", main_repo
    return None, main_repo


def clean_worktrees(
    config: WorktreeCleanupConfig, *, now: float | None = None, busy: Iterable[Path] | None = None
) -> CleanupResult:
    """Remove the finished worktrees directly under each root, then prune their repositories."""
    from omnigent.host.git_worktree import remove_worktree

    now = time.time() if now is None else now
    busy = [path.resolve() for path in (_process_paths() if busy is None else busy)]
    result = CleanupResult()
    repos: set[str] = set()
    checkouts: list[Path] = []
    candidates: list[tuple[Path, Path]] = []
    for root in config.roots:
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            worktree = child.resolve()
            checkouts.append(worktree)
            reason, main_repo = _keep_reason(worktree, config, now, busy)
            if main_repo is not None:
                repos.add(main_repo)
            if reason is not None:
                result.kept[str(child)] = reason
            else:
                candidates.append((child, worktree))
    # Only worth reading every checkout's links when something could be removed.
    links = {
        checkout: _link_targets(checkout)
        for checkout in (checkouts + [Path(repo) for repo in sorted(repos)] if candidates else [])
    }
    for child, worktree in candidates:
        linker = next(
            (
                other
                for other, targets in links.items()
                if other != worktree and any(_inside(target, worktree) for target in targets)
            ),
            None,
        )
        if linker is not None:
            result.kept[str(child)] = f"{linker} links into it"
            continue
        # It may have changed since it was checked.
        status = _git_out(["--no-optional-locks", "status", "--porcelain"], worktree)
        if status is None or status.strip():
            result.kept[str(child)] = "uncommitted or untracked changes"
            continue
        try:
            remove_worktree(worktree_path=str(worktree))
        except WorktreeError as error:
            result.kept[str(child)] = f"removal failed: {error}"
            continue
        result.removed.append(str(child))
    for repo in sorted(repos):
        # Drops only registrations whose directory is already gone.
        if _run_git(["worktree", "prune"], cwd=repo).returncode == 0:
            result.pruned_repos.append(repo)
    return result


def run_scheduled_cleanup(now: float | None = None) -> CleanupResult | None:
    """The janitor stage: clean up at most once an hour, when the owner turned it on."""
    global _last_run_at

    now = time.time() if now is None else now
    if _last_run_at is not None and now - _last_run_at < CLEANUP_INTERVAL_S:
        return None
    _last_run_at = now
    config = load_cleanup_config()
    if config is None:
        return None
    result = clean_worktrees(config, now=now)
    for path in result.removed:
        _logger.info("Removed finished worktree %s", path)
    for path, reason in sorted(result.kept.items()):
        _logger.info("Kept worktree %s: %s", path, reason)
    return result
