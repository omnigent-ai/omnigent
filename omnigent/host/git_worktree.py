"""Host-side git worktree operations for session-start worktrees.

Runs ``git`` (via argv lists, never a shell) on the host in response to
``host.create_worktree`` / ``host.remove_worktree`` frames. Branch names
are validated against git ref-format rules before reaching argv. See
designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Mapping
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from omnigent.host.workspace_git.runner import is_object_name

_logger = logging.getLogger(__name__)

# Bound every git command so a wedged git cannot pin its worker thread
# (and the orphan-reaper pause) forever. Metadata commands finish well
# within this on any repository.
_GIT_TIMEOUT_S: float = 120.0

# Total time one create may spend. Fetching and populating a worktree scale
# with repository size, so a large monorepo can legitimately take many minutes.
WORKTREE_CREATE_BUDGET_S: float = 3600.0

# Share of a create budget (at most _GIT_TIMEOUT_S) held back for rolling back a
# failed pinned checkout, so even the failure reply arrives within the budget.
_ROLLBACK_RESERVE_FRACTION: float = 0.25

# ``(deadline, budget_s)`` of the create running in this context. Every git
# command it runs, metadata included, is cut off at that time.monotonic() deadline.
_CREATE_DEADLINE: ContextVar[tuple[float, float] | None] = ContextVar(
    "_CREATE_DEADLINE", default=None
)

# Max directory-collision suffixes (``-2`` .. ``-N``) before giving up.
_MAX_DIR_COLLISION_SUFFIX: int = 50
_WORKTREE_INCLUDE_MAX_FILES = 1000
_WORKTREE_INCLUDE_MAX_BYTES = 100 * 1024 * 1024

# Chars git refuses in a ref: space, control chars, ``~^:?*[\``, DEL.
# (``..``, leading ``-``/``.``, ``/`` edges, ``.lock``, ``@{`` are
# checked separately.)
_INVALID_BRANCH_CHARS = re.compile(r"[\x00-\x20~^:?*\[\\\x7f]")


class WorktreeError(Exception):
    """Raised when a git worktree operation fails.

    The message is user-facing and surfaced verbatim in the
    ``host.*_worktree_result`` frame's ``error`` field.

    :param message: Human-readable failure reason, e.g.
        ``"not a git repository: /tmp/x"``.
    """

    def __init__(self, message: str) -> None:
        """Initialize with the user-facing error message.

        :param message: Error string surfaced to the API caller.
        """
        super().__init__(message)
        self.message = message


def validate_branch_name(name: str) -> None:
    """Validate a git branch name against ``git check-ref-format`` rules.

    :param name: Proposed branch name, e.g. ``"feature/login"``.
    :raises WorktreeError: If the name is empty or violates any
        ref-format rule. The message names the specific violation.
    """
    if not name:
        raise WorktreeError("branch name must not be empty")
    if name.startswith("-"):
        raise WorktreeError(f"branch name must not start with '-': {name!r}")
    if name.startswith("/") or name.endswith("/"):
        raise WorktreeError(f"branch name must not start or end with '/': {name!r}")
    if name.endswith("."):
        raise WorktreeError(f"branch name must not end with '.': {name!r}")
    if any(part.endswith(".lock") for part in name.split("/")):
        raise WorktreeError(f"branch name path components must not end with '.lock': {name!r}")
    if ".." in name:
        raise WorktreeError(f"branch name must not contain '..': {name!r}")
    if "//" in name:
        raise WorktreeError(f"branch name must not contain '//': {name!r}")
    if "@{" in name:
        raise WorktreeError(f"branch name must not contain '@{{': {name!r}")
    if name == "@":
        raise WorktreeError("branch name must not be '@'")
    if _INVALID_BRANCH_CHARS.search(name):
        raise WorktreeError(
            f"branch name {name!r} contains an invalid character; spaces, "
            f"control characters, and any of ~ ^ : ? * [ \\ are not allowed"
        )
    # No path component may start with '.' (e.g. ".hidden" or "a/.b").
    if any(part.startswith(".") for part in name.split("/")):
        raise WorktreeError(f"branch name path components must not start with '.': {name!r}")


def _sanitize_dirname(branch_name: str) -> str:
    """Derive a single-segment directory name from a branch name.

    Slashes collapse to ``-`` so the worktree lives in one directory.

    :param branch_name: Validated branch name, e.g. ``"feature/login"``.
    :returns: Filesystem-safe single segment, e.g. ``"feature-login"``.
    """
    return branch_name.strip("/").replace("/", "-")


def _exec_git(
    args: list[str], *, cwd: str, timeout: float, extra_env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Spawn one git command, killing it after ``timeout`` seconds.

    :param args: Git argv *after* ``git``, e.g. ``["rev-parse", "--show-toplevel"]``.
    :param cwd: Working directory to run git in.
    :param timeout: Seconds to allow before killing git.
    :returns: The completed process with captured text stdout/stderr.
    :raises FileNotFoundError: If git is not installed.
    :raises subprocess.TimeoutExpired: If the command exceeds ``timeout``.
    """
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        # Keep failure diagnostics stable for repository classification, and
        # fail a credential prompt at once instead of holding the create budget.
        env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", **(extra_env or {})},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="surrogateescape",
        timeout=timeout,
        check=False,
    )


def _run_git(
    args: list[str],
    *,
    cwd: str,
    timeout: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command, returning the completed process.

    Inside :func:`create_worktree`, the command is also cut off when the
    create's deadline arrives, and that is reported as the budget running out.

    :param args: Git argv *after* ``git``, e.g.
        ``["rev-parse", "--show-toplevel"]``. Passed as a list so no
        shell parsing occurs.
    :param cwd: Working directory to run git in, e.g.
        ``"/Users/alice/myrepo"``.
    :param timeout: Seconds to allow before killing git. Defaults to
        :data:`_GIT_TIMEOUT_S`.
    :returns: The completed process with captured text stdout/stderr.
    :raises WorktreeError: If git is not installed, the command
        exceeds ``timeout``, or the create's deadline passes.
    """
    bound = _GIT_TIMEOUT_S if timeout is None else timeout
    create_deadline = _CREATE_DEADLINE.get()
    cut_by_deadline = False
    if create_deadline is not None:
        remaining = _time_left(*create_deadline)
        if remaining < bound:
            bound, cut_by_deadline = remaining, True
    try:
        if extra_env is None:
            return _exec_git(args, cwd=cwd, timeout=bound)
        return _exec_git(args, cwd=cwd, timeout=bound, extra_env=extra_env)
    except FileNotFoundError as exc:
        raise WorktreeError("git is not installed on the host") from exc
    except subprocess.TimeoutExpired as exc:
        if create_deadline is not None and cut_by_deadline:
            raise WorktreeError(
                f"worktree creation timed out after {create_deadline[1]:.0f}s"
            ) from exc
        raise WorktreeError(f"git command timed out after {bound:.0f}s") from exc


def _run_git_within_budget(
    args: list[str], *, cwd: str, deadline: float, budget_s: float
) -> subprocess.CompletedProcess[str]:
    """Run a size-scaling git command with what is left of a create budget.

    :param args: Git argv *after* ``git``, e.g. ``["fetch"]``.
    :param cwd: Working directory to run git in.
    :param deadline: :func:`time.monotonic` value at which the budget ends.
    :param budget_s: The whole budget, named in the timeout error.
    :returns: The completed process with captured text stdout/stderr.
    :raises WorktreeError: If git is not installed, or the budget runs out
        before or during the command.
    """
    try:
        return _run_git(args, cwd=cwd, timeout=_time_left(deadline, budget_s))
    except WorktreeError as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise WorktreeError(f"worktree creation timed out after {budget_s:.0f}s") from exc
        raise


def _time_left(deadline: float, budget_s: float) -> float:
    """Return what is left of a create budget.

    :param deadline: :func:`time.monotonic` value at which the budget ends.
    :param budget_s: The whole budget, named in the timeout error.
    :returns: Seconds remaining, always positive.
    :raises WorktreeError: If the budget is already spent.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WorktreeError(f"worktree creation timed out after {budget_s:.0f}s")
    return remaining


def _rollback_timeout(deadline: float, cap: float | None) -> float:
    """Bound one rollback command by what is left before the create deadline.

    :param deadline: :func:`time.monotonic` value by which the create must reply.
    :param cap: The command's own bound, e.g. :data:`_GIT_TIMEOUT_S`; ``None``
        lets a size-scaling command use all the remaining time.
    :returns: Seconds the command may run.
    :raises WorktreeError: If no time is left for the command.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WorktreeError("no time left to roll back the worktree")
    return remaining if cap is None else min(cap, remaining)


def _git_error(label: str, result: subprocess.CompletedProcess[str]) -> WorktreeError:
    """Build a WorktreeError from a failed git command.

    Includes the exit code (always present) and stderr when non-empty,
    so no invented "unknown error" fallback is needed.

    :param label: What failed, e.g. ``"git worktree add failed"``.
    :param result: The completed process with a non-zero return code.
    :returns: A :class:`WorktreeError` with code + stderr detail.
    """
    detail = result.stderr.strip()
    suffix = f": {detail}" if detail else ""
    return WorktreeError(f"{label} (exit {result.returncode}){suffix}")


def _main_work_tree(repo_path: str) -> str:
    """Resolve the MAIN work tree for any path inside a git repo.

    ``git worktree list --porcelain`` enumerates every work tree of the
    repository; its first entry is always the main one (the checkout all
    linked worktrees share). Run from ``repo_path``, this resolves the
    same main work tree whether the user picked the main checkout, a
    subdirectory, or a *linked worktree* — so a new worktree is always
    created as a sibling of the MAIN repo (e.g.
    ``…/myrepo-worktrees/<branch>``) rather than nested inside a worktree
    the session happened to start in (which ``rev-parse --show-toplevel``
    would produce: ``…/myrepo-worktrees/feature-worktrees/<branch>``).

    :param repo_path: Absolute path inside a git repository — the
        directory the user picked, e.g.
        ``"/Users/alice/myrepo-worktrees/feature"``.
    :returns: Absolute path of the main work tree, e.g.
        ``"/Users/alice/myrepo"``.
    :raises WorktreeError: If ``repo_path`` is not a directory or not
        inside a git work tree, or the git command fails.
    """
    if not Path(repo_path).is_dir():
        raise WorktreeError(f"path is not a directory: {repo_path}")
    result = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if result.returncode != 0:
        if any(
            line.startswith("fatal: not a git repository") for line in result.stderr.splitlines()
        ):
            raise WorktreeError(f"not a git repository: {repo_path}")
        raise _git_error("git worktree list failed", result)
    for line in result.stdout.splitlines():
        # Porcelain format: the first record's ``worktree <path>`` line is
        # the main work tree; linked worktrees follow.
        if line.startswith("worktree "):
            return line[len("worktree ") :].strip()
    raise WorktreeError(f"could not resolve main work tree for {repo_path}")


@dataclass
class WorktreeInfo:
    """One entry from ``git worktree list``.

    :param path: Absolute worktree directory, e.g.
        ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param branch: Checked-out branch without the ``refs/heads/``
        prefix, e.g. ``"feature/login"``. ``None`` when the worktree
        is in detached-HEAD state.
    :param is_main: ``True`` for the repository's main work tree (the
        first ``git worktree list`` record), ``False`` for linked
        worktrees.
    :param detached: ``True`` when the worktree has a detached HEAD
        (no branch checked out).
    :param updated_at: Unix epoch seconds of the checked-out HEAD commit, or
        ``None`` when the commit timestamp cannot be resolved.
    """

    path: str
    branch: str | None
    is_main: bool
    detached: bool
    updated_at: int | None = None


def _commit_updated_ats(repo_root: str, heads: list[str | None]) -> dict[str, int]:
    """Return checked-out commit timestamps with one bounded local git call."""
    unique_heads = list(
        dict.fromkeys(head for head in heads if head is not None and is_object_name(head))
    )
    if not unique_heads:
        return {}
    result = _run_git(
        [
            "-c",
            "protocol.allow=never",
            "log",
            "--no-walk=unsorted",
            "--no-show-signature",
            "--format=%H%x00%ct",
            "--end-of-options",
            *unique_heads,
            "--",
        ],
        cwd=repo_root,
        extra_env={"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
    )
    if result.returncode != 0:
        return {}
    timestamps: dict[str, int] = {}
    for line in result.stdout.splitlines():
        head, separator, raw_timestamp = line.partition("\0")
        if separator == "":
            continue
        try:
            timestamps[head] = int(raw_timestamp)
        except ValueError:
            continue
    return timestamps


def list_worktrees(*, repo_path: str, for_cleanup: bool = False) -> list[WorktreeInfo]:
    """List the git worktrees of the repository containing ``repo_path``.

    Resolves the main work tree first (so a linked worktree resolves the
    same list as the main checkout), then parses
    ``git worktree list --porcelain``. The first record is always the
    main work tree; the rest are linked worktrees.

    :param repo_path: Absolute path inside a git repository — the
        directory the user picked, e.g. ``"/Users/alice/myrepo"``.
        If removed or replaced by a file, resolve from a surviving parent.
    :param for_cleanup: Recover a stored canonical workspace without following
        replacement symlinks. The caller must verify the recorded cleanup root.
    :returns: One :class:`WorktreeInfo` per worktree, main first.
    :raises WorktreeError: If ``repo_path`` is not a directory or not
        inside a git work tree, or if ``git worktree list`` fails.
    """
    search_path = Path(repo_path)
    # Picker paths may use symlinks; stored cleanup paths were already canonicalized.
    if for_cleanup:
        for ancestor in reversed((search_path, *search_path.parents)):
            if ancestor.is_symlink():
                search_path = ancestor.parent
                break
    while not search_path.is_dir() and search_path.parent != search_path:
        search_path = search_path.parent
    repo_root = _main_work_tree(str(search_path))
    result = _run_git(["worktree", "list", "--porcelain"], cwd=repo_root)
    if result.returncode != 0:
        raise _git_error("git worktree list failed", result)

    records: list[tuple[str, str | None, bool, str | None]] = []
    path: str | None = None
    branch: str | None = None
    head: str | None = None
    detached = False
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip()
            branch = None
            head = None
            detached = False
        elif line.startswith("HEAD "):
            head = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            detached = True
        elif line == "" and path is not None:
            # Blank line terminates a record.
            records.append((path, branch, detached, head))
            path = None
    # The porcelain output may omit a trailing blank line for the last record.
    if path is not None:
        records.append((path, branch, detached, head))
    updated_ats = _commit_updated_ats(repo_root, [record[3] for record in records])
    return [
        WorktreeInfo(
            path=worktree_path,
            branch=worktree_branch,
            is_main=index == 0,
            detached=worktree_detached,
            updated_at=updated_ats.get(worktree_head) if worktree_head is not None else None,
        )
        for index, (worktree_path, worktree_branch, worktree_detached, worktree_head) in enumerate(
            records
        )
    ]


def _local_branch_exists(repo_root: str, branch_name: str) -> bool:
    """Return whether a local branch already exists in the repo.

    :param repo_root: Absolute repo work-tree root, e.g.
        ``"/Users/alice/myrepo"``.
    :param branch_name: Branch name to check, e.g. ``"feature/login"``.
    :returns: ``True`` if ``refs/heads/<branch_name>`` resolves.
    """
    return (
        _run_git(
            ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            cwd=repo_root,
        ).returncode
        == 0
    )


def _resolve_worktree_path(repo_root: str, branch_name: str) -> Path:
    """Compute a collision-free sibling worktree directory path.

    Places the worktree at
    ``<parent-of-repo-root>/<repo-name>-worktrees/<sanitized-branch>``,
    appending a numeric suffix if that path already exists on disk.

    :param repo_root: Absolute repo work-tree root, e.g.
        ``"/Users/alice/myrepo"``.
    :param branch_name: Validated branch name, e.g.
        ``"feature/login"``.
    :returns: A path that does not yet exist, e.g.
        ``Path("/Users/alice/myrepo-worktrees/feature-login")``.
    :raises WorktreeError: If no free path is found within
        :data:`_MAX_DIR_COLLISION_SUFFIX` attempts.
    """
    root = Path(repo_root)
    base_dir = root.parent / f"{root.name}-worktrees"
    dirname = _sanitize_dirname(branch_name)
    candidate = base_dir / dirname
    if not candidate.exists():
        return candidate
    for suffix in range(2, _MAX_DIR_COLLISION_SUFFIX + 1):
        candidate = base_dir / f"{dirname}-{suffix}"
        if not candidate.exists():
            return candidate
    raise WorktreeError(
        f"could not find a free worktree directory under {base_dir} "
        f"after {_MAX_DIR_COLLISION_SUFFIX} attempts"
    )


def _ensure_base_resolvable(
    repo_root: str, base_branch: str, *, deadline: float, budget_s: float
) -> None:
    """Make ``base_branch`` resolvable, fetching once if needed.

    If the base ref doesn't resolve locally (e.g. a remote-tracking
    branch not yet fetched), attempt a single ``git fetch`` and
    re-check. A fetch failure (offline) is not fatal on its own — the
    subsequent re-check produces the user-facing error.

    :param repo_root: Absolute repo work-tree root, e.g.
        ``"/Users/alice/myrepo"``.
    :param base_branch: Base ref the user requested, e.g. ``"main"``
        or ``"origin/main"``.
    :param deadline: :func:`time.monotonic` end of the create budget,
        which bounds the size-scaling ``git fetch``.
    :param budget_s: The whole create budget, named in a timeout error.
    :raises WorktreeError: If the base ref cannot be resolved even
        after a fetch attempt.
    """
    # --end-of-options forces git to treat the user-supplied base_branch as a
    # rev, never an option, so a value like "--exec-path" can't inject a git
    # flag (argv-only, no shell). Note: a bare "--" would not work here — git
    # rev-parse treats args after "--" as pathspecs, not revs.
    if (
        _run_git(
            ["rev-parse", "--verify", "--quiet", "--end-of-options", base_branch], cwd=repo_root
        ).returncode
        == 0
    ):
        return
    # Best-effort fetch from the default remote, then re-verify.
    _run_git_within_budget(["fetch"], cwd=repo_root, deadline=deadline, budget_s=budget_s)
    if (
        _run_git(
            ["rev-parse", "--verify", "--quiet", "--end-of-options", base_branch], cwd=repo_root
        ).returncode
        != 0
    ):
        raise WorktreeError(f"base branch does not exist: {base_branch}")


@dataclass
class CreatedWorktree:
    """Result of a successful worktree creation.

    :param worktree_path: Absolute path of the created worktree
        directory, e.g.
        ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param branch: The branch checked out in the worktree, e.g.
        ``"feature/login"``.
    :param workspace: Selected directory relocated into the new worktree.
    """

    worktree_path: str
    branch: str
    workspace: str


def create_worktree(
    *,
    repo_path: str,
    branch_name: str,
    base_branch: str | None = None,
    existing_branch: bool = False,
    timeout_s: float | None = None,
) -> CreatedWorktree:
    """Create a git worktree with a new — or existing — branch checked out.

    Resolves the repo root, picks a collision-free sibling directory,
    and runs ``git worktree add -b`` (fetching once if ``base_branch``
    isn't locally resolvable). With ``existing_branch`` the branch must
    already exist and not be checked out in any live worktree; stale
    registrations (a worktree whose directory was deleted from disk)
    are pruned first, and the branch is checked out without ``-b`` —
    the recreate path for a deleted worktree.

    :param repo_path: Absolute path inside the source repo — the
        directory the user picked, e.g. ``"/Users/alice/myrepo"``.
    :param branch_name: New branch to create and check out, e.g.
        ``"feature/login"``. With ``existing_branch``, the pre-existing
        branch to check out instead.
    :param base_branch: Optional base ref, e.g. ``"main"``. ``None``
        branches from the repo's current ``HEAD``. Invalid with
        ``existing_branch`` (an existing branch has no base to fork).
    :param existing_branch: When ``True``, check out the pre-existing
        ``branch_name`` into a fresh worktree instead of creating a new
        branch.
    :param timeout_s: Seconds the whole create may take. Fetch,
        ``worktree add`` and ``checkout`` share what remains of it;
        metadata commands keep their own short bound within it. When a failed
        pinned checkout may need rolling back, those commands stop early
        so the rollback also finishes within ``timeout_s``. ``None`` uses
        :data:`WORKTREE_CREATE_BUDGET_S`.
    :returns: The worktree root, branch, and relocated selected directory.
    :raises WorktreeError: If the branch name is invalid, the path is
        not a git repo, the base ref can't be resolved, or
        ``git worktree add`` fails (e.g. the branch already exists in
        create mode, is missing or still checked out in
        existing-branch mode).
    """
    budget_s = WORKTREE_CREATE_BUDGET_S if timeout_s is None else timeout_s
    deadline = time.monotonic() + budget_s
    token = _CREATE_DEADLINE.set((deadline, budget_s))
    try:
        return _create_worktree(
            repo_path=repo_path,
            branch_name=branch_name,
            base_branch=base_branch,
            existing_branch=existing_branch,
            deadline=deadline,
            budget_s=budget_s,
        )
    finally:
        _CREATE_DEADLINE.reset(token)


def _create_worktree(
    *,
    repo_path: str,
    branch_name: str,
    base_branch: str | None,
    existing_branch: bool,
    deadline: float,
    budget_s: float,
) -> CreatedWorktree:
    """Do :func:`create_worktree`'s work against its deadline.

    :param deadline: :func:`time.monotonic` value by which the create must return.
    :param budget_s: The whole budget, named in a timeout error.
    """
    validate_branch_name(branch_name)
    if existing_branch and base_branch is not None:
        raise WorktreeError("base_branch cannot be set when checking out an existing branch")
    # Always create the worktree off the MAIN work tree, even when
    # ``repo_path`` is itself a linked worktree (e.g. the fork-resume
    # picker prefilled a worktree as the source). Otherwise the new
    # worktree would nest under the picked worktree
    # (``…/feature-worktrees/<branch>``); resolving to the main repo keeps
    # all worktrees as siblings (``…/myrepo-worktrees/<branch>``).
    repo_root = _main_work_tree(repo_path)
    prefix = _run_git(["rev-parse", "--show-prefix"], cwd=repo_path)
    if prefix.returncode != 0:
        raise _git_error("could not resolve selected repository directory", prefix)
    relative_directory = prefix.stdout.rstrip("\n")
    if existing_branch:
        if not _local_branch_exists(repo_root, branch_name):
            raise WorktreeError(
                f"branch {branch_name!r} does not exist; cannot recreate its worktree"
            )
        # A deleted worktree directory leaves a stale registration that
        # keeps the branch "in use" — prune it so the add below can
        # check the branch out again. Prune only drops registrations
        # whose directories are gone; live worktrees are untouched.
        _run_git(["worktree", "prune"], cwd=repo_root)
        live = next(
            (wt for wt in list_worktrees(repo_path=repo_root) if wt.branch == branch_name),
            None,
        )
        if live is not None:
            raise WorktreeError(
                f"branch {branch_name!r} is already checked out at {live.path}; "
                "remove that worktree first or choose a different branch name"
            )
    # Friendly pre-check before git's raw "branch already exists" error.
    # We don't reuse the existing worktree: two sessions sharing one
    # working tree would clobber each other (designs/SESSION_GIT_WORKTREE.md).
    elif _local_branch_exists(repo_root, branch_name):
        raise WorktreeError(
            f"a branch named {branch_name!r} already exists; choose a different branch name"
        )
    # A pinned checkout (see below) is rolled back if it fails, inside the same budget.
    work_deadline = deadline
    if relative_directory:
        work_deadline -= min(_GIT_TIMEOUT_S, budget_s * _ROLLBACK_RESERVE_FRACTION)
        _CREATE_DEADLINE.set((work_deadline, budget_s))
    if base_branch is not None:
        _ensure_base_resolvable(repo_path, base_branch, deadline=work_deadline, budget_s=budget_s)
    validated_commit: str | None = None
    if relative_directory:
        revision = f"refs/heads/{branch_name}" if existing_branch else (base_branch or "HEAD")
        resolved = _run_git(
            ["rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"], cwd=repo_path
        )
        if resolved.returncode != 0:
            raise _git_error("could not resolve worktree revision", resolved)
        validated_commit = resolved.stdout.strip()
        directory = _run_git(
            ["cat-file", "-t", f"{validated_commit}:{relative_directory.rstrip('/')}"],
            cwd=repo_root,
        )
        if directory.returncode != 0:
            raise WorktreeError(
                f"selected directory {relative_directory!r} does not exist in {revision!r}; "
                "choose another directory or base branch"
            )
        if directory.stdout.strip() != "tree":
            raise WorktreeError(
                f"selected path {relative_directory!r} is not a directory in {revision!r}; "
                "choose another directory or base branch"
            )
    worktree_path = _resolve_worktree_path(repo_root, branch_name)
    worktree_path.parent.mkdir(parents=True, exist_ok=True)

    if existing_branch:
        # --end-of-options: treat the branch as a rev, never a git flag
        # (argv-only, no shell). No ``-b`` — the branch already exists.
        add_args = ["worktree", "add", str(worktree_path), "--end-of-options", branch_name]
    else:
        add_args = ["worktree", "add", "-b", branch_name, str(worktree_path)]
        if validated_commit is not None:
            # Let Git set up tracking from the requested ref before checking out the pinned commit.
            add_args.insert(2, "--no-checkout")
        if base_branch is not None:
            add_args += ["--end-of-options", base_branch]
    # Resolve HEAD in the selected checkout; placement still uses the main repository.
    result = _run_git_within_budget(
        add_args, cwd=repo_path, deadline=work_deadline, budget_s=budget_s
    )
    if result.returncode != 0:
        raise _git_error("git worktree add failed", result)
    if validated_commit is not None:
        try:
            if existing_branch:
                checked_out = _run_git(["rev-parse", "--verify", "HEAD"], cwd=str(worktree_path))
                if checked_out.returncode != 0:
                    raise _git_error("could not verify worktree revision", checked_out)
                if checked_out.stdout.strip() != validated_commit:
                    raise WorktreeError(
                        f"branch {branch_name!r} changed during worktree creation; retry"
                    )
            else:
                # This request owns the new branch and its not-yet-populated checkout.
                checkout = _run_git_within_budget(
                    ["checkout", "--force", "-B", branch_name, validated_commit],
                    cwd=str(worktree_path),
                    deadline=work_deadline,
                    budget_s=budget_s,
                )
                if checkout.returncode != 0:
                    raise _git_error("could not check out validated worktree revision", checkout)
        except WorktreeError:
            # The rollback may use the reserve kept back from the work above.
            _CREATE_DEADLINE.set((deadline, budget_s))
            try:
                remove_worktree(
                    worktree_path=str(worktree_path),
                    branch=branch_name,
                    delete_branch=not existing_branch,
                    deadline=deadline,
                )
            except WorktreeError:
                _logger.warning("Could not roll back worktree %s", worktree_path, exc_info=True)
            raise
    _CREATE_DEADLINE.set((deadline, budget_s))
    _copy_worktree_includes(repo_root, worktree_path, deadline, budget_s)
    return CreatedWorktree(
        worktree_path=str(worktree_path),
        branch=branch_name,
        workspace=str(worktree_path / relative_directory),
    )


def _include_names_directory(patterns: str, directory: str) -> bool:
    """Check if a pattern's first name matches a name in the ignored directory's path."""
    components = directory.rstrip("/").split("/")
    for pattern in patterns.split("\n"):
        pattern = pattern.rstrip("\r")
        if not pattern or pattern[0] in "#!":
            continue
        if pattern.startswith((r"\#", r"\!")):
            pattern = pattern[1:]
        anywhere = pattern.startswith("**/") or "/" not in pattern.rstrip("/")
        first = pattern.removeprefix("**/").lstrip("/").split("/", 1)[0]
        first = re.sub(
            r"\\(.)", lambda match: f"[{match[1]}]" if match[1] in "*?[" else match[1], first
        )
        names = components if anywhere else components[:1]
        if any(fnmatch.fnmatchcase(name, first) for name in names):
            return True
    return False


def _copy_worktree_include_file(
    repo_root: str, worktree_path: Path, name: str, created_dirs: set[Path]
) -> int | None:
    """Copy one file without following symlinks or overwriting a destination."""
    parts = name.split("/")
    source, destination = Path(repo_root), worktree_path
    for part in parts[:-1]:
        source, destination = source / part, destination / part
        if destination.is_symlink() or (os.path.lexists(destination) and not destination.is_dir()):
            raise OSError("destination parent is a symlink or not a directory")
        if not destination.exists():
            destination.mkdir()
            created_dirs.add(destination)
    source, destination = source / parts[-1], destination / parts[-1]
    if os.path.lexists(destination):
        return None
    info = source.lstat()
    try:
        shutil.copy2(source, destination, follow_symlinks=False)
    except OSError:
        destination.unlink(missing_ok=True)
        raise
    return info.st_size


def _copy_worktree_includes(
    repo_root: str, worktree_path: Path, deadline: float, budget_s: float
) -> None:
    """Copy included, ignored files within the create budget, warning on failures."""
    # Only the main checkout chooses which private files may enter a worktree.
    include = Path(repo_root) / ".worktreeinclude"
    try:
        if not stat.S_ISREG(include.lstat().st_mode):
            raise OSError(".worktreeinclude is not a regular file")
    except FileNotFoundError:
        return
    except OSError as exc:
        _logger.warning("Cannot read .worktreeinclude; files left out: %s", exc)
        return
    issues: list[str] = []
    try:
        patterns = os.fsdecode(include.read_bytes())
        ignored = _run_git(
            ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
            cwd=repo_root,
        )
        if ignored.returncode:
            raise _git_error("could not list ignored files", ignored)
        matches = _run_git(
            ["ls-files", "--others", "--ignored", f"--exclude-from={include}", "-z"], cwd=repo_root
        )
        if matches.returncode:
            raise _git_error("could not list .worktreeinclude matches", matches)
        ignored_paths = set(ignored.stdout.split("\0"))
        singles: list[str] = []
        directories: dict[str, list[str]] = {}
        for path in matches.stdout.split("\0"):
            if not path or path.endswith("/"):
                continue
            _time_left(deadline, budget_s)
            parts = path.split("/")
            parent = next(
                (
                    "/".join(parts[:i]) + "/"
                    for i in range(1, len(parts))
                    if "/".join(parts[:i]) + "/" in ignored_paths
                ),
                None,
            )
            if path not in ignored_paths and (
                parent is None or not _include_names_directory(patterns, parent)
            ):
                continue
            if parent is None:
                singles.append(path)
            else:
                directories.setdefault(parent, []).append(path)
        copied_files = copied_bytes = 0
        for name, paths in [(path, [path]) for path in singles] + list(directories.items()):
            _time_left(deadline, budget_s)
            label = f"{name} ({len(paths)} files)" if name in directories else repr(name)
            if copied_files + len(paths) > _WORKTREE_INCLUDE_MAX_FILES:
                issues.append(f"{label}: file limit")
                continue
            try:
                group_bytes = sum((Path(repo_root) / path).lstat().st_size for path in paths)
            except OSError as exc:
                issues.append(f"{label}: {exc}")
                continue
            if copied_bytes + group_bytes > _WORKTREE_INCLUDE_MAX_BYTES:
                issues.append(f"{label}: byte limit")
                continue
            created_files: list[Path] = []
            created_dirs: set[Path] = set()
            group_copied_bytes = 0
            try:
                for path in paths:
                    _time_left(deadline, budget_s)
                    size = _copy_worktree_include_file(
                        repo_root, worktree_path, path, created_dirs
                    )
                    if size is not None:
                        created_files.append(worktree_path / path)
                        group_copied_bytes += size
            except (OSError, WorktreeError) as exc:
                for file in reversed(created_files):
                    with suppress(OSError):
                        file.unlink()
                for directory in sorted(
                    created_dirs, key=lambda item: len(item.parts), reverse=True
                ):
                    with suppress(OSError):
                        directory.rmdir()
                issues.append(f"{label}: {exc}")
                if isinstance(exc, WorktreeError):
                    break
            else:
                copied_files += len(created_files)
                copied_bytes += group_copied_bytes
    except (OSError, WorktreeError) as exc:
        issues.append(f"remaining files left out: {exc}")
    if issues:
        _logger.warning(".worktreeinclude left files out: %s", "; ".join(issues))


def _main_repo_for_worktree(worktree_path: str, *, timeout: float | None = None) -> str:
    """Find the main repository work tree for a linked worktree.

    Uses ``git rev-parse --git-common-dir`` (which points at the
    shared ``.git`` of the main work tree) and returns that directory's
    parent. Run from inside the worktree so the relative result
    resolves correctly.

    :param worktree_path: Absolute path of a linked worktree, e.g.
        ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param timeout: Bound for the git call; ``None`` uses :data:`_GIT_TIMEOUT_S`.
    :returns: Absolute path of the main repo work tree, e.g.
        ``"/Users/alice/myrepo"``.
    :raises WorktreeError: If ``worktree_path`` is missing or not part
        of a git repository.
    """
    if not Path(worktree_path).exists():
        raise WorktreeError(f"worktree path does not exist: {worktree_path}")
    result = _run_git(["rev-parse", "--git-common-dir"], cwd=worktree_path, timeout=timeout)
    if result.returncode != 0:
        raise WorktreeError(f"not a git worktree: {worktree_path}")
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (Path(worktree_path) / common_dir).resolve()
    return str(common_dir.parent)


def remove_worktree(
    *,
    worktree_path: str,
    branch: str | None = None,
    delete_branch: bool = False,
    deadline: float | None = None,
) -> None:
    """Remove a git worktree and optionally delete its branch.

    Removes the directory with ``--force``, then (if requested) deletes
    the branch — in that order, since git refuses to delete a branch
    still checked out in a linked worktree. ``git worktree remove``
    refuses to remove the main work tree.

    :param worktree_path: Canonical absolute root of the worktree to remove,
        e.g. ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param branch: Branch to delete when ``delete_branch`` is
        ``True``, e.g. ``"feature/login"``. ``None`` skips branch
        deletion.
    :param delete_branch: When ``True``, run ``git branch -D`` on
        ``branch`` after removing the worktree directory.
    :param deadline: :func:`time.monotonic` value by which a create's
        rollback must finish. ``git worktree remove`` may then use all the
        remaining time, which can outlast the metadata bound on a large
        worktree, and every other command keeps its own bound within it.
        ``None`` gives each command :data:`_GIT_TIMEOUT_S`.
    :raises WorktreeError: If the branch name or worktree path is invalid,
        a git command fails, or ``deadline`` passes.
    """

    def bound(cap: float | None) -> float | None:
        return None if deadline is None else _rollback_timeout(deadline, cap)

    if delete_branch and branch is not None:
        validate_branch_name(branch)

    if not Path(worktree_path).exists():
        raise WorktreeError(f"worktree path does not exist: {worktree_path}")
    if not Path(worktree_path).is_dir():
        raise WorktreeError(f"worktree path is not a directory: {worktree_path}")
    main_repo = _main_repo_for_worktree(worktree_path, timeout=bound(_GIT_TIMEOUT_S))
    root = _run_git(
        ["rev-parse", "--show-toplevel"], cwd=worktree_path, timeout=bound(_GIT_TIMEOUT_S)
    )
    if root.returncode != 0:
        raise _git_error("could not resolve worktree root", root)
    if os.path.normcase(root.stdout.strip()) != os.path.normcase(os.path.abspath(worktree_path)):
        raise WorktreeError(f"path is not the expected worktree root: {worktree_path}")
    remove_result = _run_git(
        ["worktree", "remove", "--force", "--", root.stdout.strip()],
        cwd=main_repo,
        timeout=bound(None),
    )
    if remove_result.returncode != 0:
        raise _git_error("git worktree remove failed", remove_result)
    if delete_branch and branch is not None:
        branch_result = _run_git(
            ["branch", "-D", "--end-of-options", branch],
            cwd=main_repo,
            timeout=bound(_GIT_TIMEOUT_S),
        )
        if branch_result.returncode != 0:
            raise _git_error("git branch -D failed", branch_result)
