"""Host-side git worktree operations for session-start worktrees.

Runs ``git`` (via argv lists, never a shell) on the host in response to
``host.create_worktree`` / ``host.remove_worktree`` frames. Branch names
are validated against git ref-format rules before reaching argv. See
designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from omnigent.runtime.filesystem_registry import detect_git_root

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

# Sidecar suffix; authoritative membership and progress live in each source Git directory.
_MULTI_REPO_MANIFEST = ".omnigent-worktrees.json"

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


def _exec_git(args: list[str], *, cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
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
        env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _run_git(
    args: list[str],
    *,
    cwd: str,
    timeout: float | None = None,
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
        return _exec_git(args, cwd=cwd, timeout=bound)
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
    unique_heads = list(dict.fromkeys(head for head in heads if head is not None))
    if not unique_heads:
        return {}
    result = _run_git(
        ["log", "--no-walk=unsorted", "--format=%H%x00%ct", *unique_heads, "--"],
        cwd=repo_root,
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
    try:
        repo_root = _main_work_tree(str(search_path))
    except WorktreeError as exc:
        if str(exc) != f"not a git repository: {search_path}":
            raise
        if not for_cleanup:
            search_path = search_path.resolve()
        members = _workspace_members(search_path)
        if members is None:
            raise
        branches = {member.tree.branch for member in members}
        return [
            WorktreeInfo(
                path=str(search_path),
                branch=next(iter(branches)) if len(branches) == 1 else None,
                is_main=False,
                detached=any(member.tree.detached for member in members),
                updated_at=max((member.tree.updated_at or 0 for member in members), default=0)
                or None,
            )
        ]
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


def _resolve_worktree_path(
    repo_root: str, branch_name: str, *, workspace_manifest: bool = False
) -> Path:
    """Compute a collision-free sibling worktree directory path.

    Places the worktree at
    ``<parent-of-repo-root>/<repo-name>-worktrees/<sanitized-branch>``,
    appending a numeric suffix if that path already exists on disk.

    :param repo_root: Absolute repo work-tree root, e.g.
        ``"/Users/alice/myrepo"``.
    :param branch_name: Validated branch name, e.g.
        ``"feature/login"``.
    :param workspace_manifest: Also reserve the multi-repository metadata sidecar.
    :returns: A path that does not yet exist, e.g.
        ``Path("/Users/alice/myrepo-worktrees/feature-login")``.
    :raises WorktreeError: If no free path is found within
        :data:`_MAX_DIR_COLLISION_SUFFIX` attempts.
    """
    root = Path(repo_root)
    base_dir = root.parent / f"{root.name}-worktrees"
    dirname = _sanitize_dirname(branch_name)
    for suffix in range(1, _MAX_DIR_COLLISION_SUFFIX + 1):
        candidate = base_dir / (dirname if suffix == 1 else f"{dirname}-{suffix}")
        if not candidate.exists() and not (
            workspace_manifest and os.path.lexists(_workspace_manifest(candidate))
        ):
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

    For a plain folder, creates a worktree for each discovered direct-child repository.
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
    destination: Path | None = None,
) -> CreatedWorktree:
    """Do :func:`create_worktree`'s work against its deadline.

    :param destination: Explicit child placement for a multi-repository workspace.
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
    try:
        repo_root = _main_work_tree(repo_path)
    except WorktreeError as exc:
        if destination is not None or str(exc) != f"not a git repository: {repo_path}":
            raise
        roots = {}
        try:
            # Match sibling discovery, without the Changes view's cache-name/count filters.
            with os.scandir(repo_path) as entries:
                for entry in entries:
                    _time_left(deadline, budget_s)
                    if entry.is_dir(follow_symlinks=False):
                        root = Path(entry.path)
                        if detect_git_root(root) == root.resolve():
                            roots[entry.name] = root
        except OSError:
            raise exc from None
        if not roots:
            raise
        return _create_workspace_worktrees(
            roots=roots,
            repo_path=repo_path,
            branch_name=branch_name,
            base_branch=base_branch,
            existing_branch=existing_branch,
            deadline=deadline,
            budget_s=budget_s,
        )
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
    worktree_path = destination or _resolve_worktree_path(repo_root, branch_name)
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
    return CreatedWorktree(
        worktree_path=str(worktree_path),
        branch=branch_name,
        workspace=str(worktree_path / relative_directory),
    )


def _same_path(first: str | Path, second: str | Path) -> bool:
    """Compare Git and native path spellings using the single-repository convention."""
    return os.path.normcase(os.path.abspath(first)) == os.path.normcase(os.path.abspath(second))


def _workspace_manifest(workspace: Path) -> Path:
    """Keep session metadata beside, never inside, the selected workspace content."""
    return workspace.parent / f".{workspace.name}{_MULTI_REPO_MANIFEST}"


def _workspace_receipt(source: str, workspace: Path) -> Path:
    """Locate a source-owned record independently of the editable workspace sidecar."""
    result = _run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=source)
    if result.returncode:
        raise _git_error("could not resolve repository metadata", result)
    identity = hashlib.sha256(os.path.normcase(str(workspace)).encode()).hexdigest()
    return Path(result.stdout.strip()) / "omnigent-workspaces" / f"{identity}.json"


@dataclass
class _WorkspaceMember:
    """A recorded repository and its resumable worktree/branch cleanup state."""

    source: str
    tree: WorktreeInfo
    receipt: Path
    metadata: dict[str, object]
    created: bool = False
    branch_owned: bool = False
    done: bool = False
    registered: bool = False

    def save(self, *, exclusive: bool = False) -> None:
        """Persist progress before destructive operations, without truncating old state."""
        state = {
            "metadata": self.metadata,
            "created": self.created,
            "branch_owned": self.branch_owned,
            "done": self.done,
        }
        if exclusive:
            self.receipt.parent.mkdir(parents=True, exist_ok=True)
            with self.receipt.open("x") as stream:
                json.dump(state, stream)
        else:
            temporary = self.receipt.with_suffix(".tmp")
            try:
                with temporary.open("x") as stream:
                    json.dump(state, stream)
                temporary.replace(self.receipt)
            finally:
                temporary.unlink(missing_ok=True)

    def refresh(self) -> None:
        """Consult the recorded source, including registrations with missing directories."""
        tree = next(
            (
                tree
                for tree in list_worktrees(repo_path=self.source)
                if _same_path(tree.path, self.tree.path) and not tree.is_main
            ),
            None,
        )
        self.registered = tree is not None
        if tree is not None:
            self.tree = tree
        child = Path(self.tree.path)
        if child.is_symlink() or (
            child.exists()
            and (
                self.done
                or tree is None
                or not child.is_dir()
                or not _same_path(_main_work_tree(str(child)), self.source)
            )
        ):
            raise WorktreeError(f"path is not the expected worktree root: {child}")


def _remove_workspace_member(
    member: _WorkspaceMember,
    *,
    branch: str | None,
    delete_branch: bool,
    deadline: float | None = None,
    rollback: bool = False,
) -> None:
    """Resume one member without touching branches from unsuccessful adds."""
    if member.done or not member.created:
        return
    if branch is not None and member.tree.branch != branch:
        raise WorktreeError(f"branch changed for worktree: {member.tree.path}")
    if member.registered:
        result = _run_git(
            ["worktree", "remove", "--force", member.tree.path],
            cwd=member.source,
            timeout=None if deadline is None else _rollback_timeout(deadline, None),
        )
        if result.returncode:
            raise _git_error(f"could not remove {member.tree.path}", result)
        member.registered = False
    if delete_branch and branch is not None and (not rollback or member.branch_owned):
        if _local_branch_exists(member.source, branch):
            result = _run_git(["branch", "-D", branch], cwd=member.source)
            if result.returncode:
                raise _git_error(f"could not delete branch in {member.source}", result)
    member.done = True
    member.save()


def _finish_workspace_cleanup(workspace: Path, members: list[_WorkspaceMember]) -> None:
    """Discard completed metadata, preserving user files outside the repositories."""
    _workspace_manifest(workspace).unlink(missing_ok=True)
    for member in members:
        member.receipt.unlink(missing_ok=True)
        if not any(member.receipt.parent.iterdir()):
            member.receipt.parent.rmdir()
    if not any(workspace.iterdir()):
        workspace.rmdir()


def _create_workspace_worktrees(
    *,
    roots: dict[str, Path],
    repo_path: str,
    branch_name: str,
    base_branch: str | None,
    existing_branch: bool,
    deadline: float,
    budget_s: float,
) -> CreatedWorktree:
    """Create worktrees for sibling repositories, recording ownership for rollback."""
    workspace = _resolve_worktree_path(
        str(Path(repo_path).resolve()), branch_name, workspace_manifest=True
    )
    manifest = _workspace_manifest(workspace)
    workspace_created = False
    manifest_created = False
    work_deadline = deadline - min(_GIT_TIMEOUT_S, budget_s * _ROLLBACK_RESERVE_FRACTION)
    members: list[_WorkspaceMember] = []
    repository: Path | None = None
    try:
        workspace.mkdir(parents=True)
        workspace_created = True
        _CREATE_DEADLINE.set((work_deadline, budget_s))
        sources = {}
        receipts: dict[str, Path] = {}
        for name, repository in sorted(roots.items()):
            sources[name] = _main_work_tree(str(repository))
            receipt = _workspace_receipt(sources[name], workspace)
            duplicate = next(
                (other for other, path in receipts.items() if _same_path(path, receipt)), None
            )
            if duplicate is not None:
                raise WorktreeError(f"children {duplicate!r} and {name!r} use the same repository")
            receipts[name] = receipt
        metadata: dict[str, object] = {
            "workspace": str(workspace),
            "repositories": sources,
            "branch": branch_name,
        }
        for name in sorted(roots):
            member = _WorkspaceMember(
                sources[name],
                WorktreeInfo(str(workspace / name), branch_name, False, False),
                receipts[name],
                metadata,
            )
            member.save(exclusive=True)
            members.append(member)
        repository = None
        # A sibling sidecar cannot overlap source files or any child repository name.
        with manifest.open("x") as stream:
            manifest_created = True
            json.dump(metadata, stream)
        for member in members:
            repository = roots[Path(member.tree.path).name]
            _CREATE_DEADLINE.set((work_deadline, budget_s))
            try:
                _create_worktree(
                    repo_path=str(repository),
                    branch_name=branch_name,
                    base_branch=base_branch,
                    existing_branch=existing_branch,
                    deadline=work_deadline,
                    budget_s=budget_s,
                    destination=Path(member.tree.path),
                )
            finally:
                # A registration at our exclusively reserved path proves add created the branch.
                _CREATE_DEADLINE.set((deadline, budget_s))
                member.refresh()
                if member.registered:
                    member.created = True
                    member.branch_owned = not existing_branch
                    member.save()
    except (WorktreeError, OSError) as exc:
        _CREATE_DEADLINE.set((deadline, budget_s))
        rollback_errors = []
        for member in reversed(members):
            try:
                _remove_workspace_member(
                    member,
                    branch=branch_name,
                    delete_branch=True,
                    deadline=deadline,
                    rollback=True,
                )
            except (WorktreeError, OSError) as rollback_error:
                rollback_errors.append(f"{member.tree.path}: {rollback_error}")
        try:
            if not rollback_errors:
                if manifest_created:
                    _finish_workspace_cleanup(workspace, members)
                else:
                    for member in members:
                        member.receipt.unlink()
                        if not any(member.receipt.parent.iterdir()):
                            member.receipt.parent.rmdir()
                    if workspace_created:
                        workspace.rmdir()
        except OSError as rollback_error:
            rollback_errors.append(str(rollback_error))
        detail = f"; rollback failed: {'; '.join(rollback_errors)}" if rollback_errors else ""
        label = f"repository {repository.name!r}" if repository else "workspace worktree creation"
        raise WorktreeError(f"{label}: {exc}{detail}") from exc
    return CreatedWorktree(str(workspace), branch_name, str(workspace))


def _workspace_members(workspace: Path) -> list[_WorkspaceMember] | None:
    """Validate membership against source-owned records before any group mutation."""
    manifest = _workspace_manifest(workspace)
    if not manifest.exists():
        return None
    if not _same_path(workspace.resolve(), workspace) or manifest.is_symlink():
        raise WorktreeError(f"path is not the expected worktree root: {workspace}")
    try:
        metadata = json.loads(manifest.read_text())
        if not isinstance(metadata, dict) or not _same_path(
            metadata.get("workspace", ""), workspace
        ):
            raise ValueError("workspace changed")
        roots, branch = metadata.get("repositories"), metadata.get("branch")
        if not isinstance(roots, dict) or not roots or not isinstance(branch, str):
            raise ValueError("missing repositories or branch")
        members = []
        for name, source in roots.items():
            if (
                not isinstance(name, str)
                or name in {"", ".", ".."}
                or Path(name).name != name
                or not isinstance(source, str)
            ):
                raise ValueError("invalid repository name")
            receipt = _workspace_receipt(source, workspace)
            state = json.loads(receipt.read_text())
            if (
                not isinstance(state, dict)
                or state.get("metadata") != metadata
                or any(
                    not isinstance(state.get(key), bool)
                    for key in ("created", "branch_owned", "done")
                )
            ):
                raise ValueError("membership differs from creation record")
            member = _WorkspaceMember(
                source,
                WorktreeInfo(str(workspace / name), branch, False, False),
                receipt,
                metadata,
                created=state["created"],
                branch_owned=state["branch_owned"],
                done=state["done"],
            )
            member.refresh()
            members.append(member)
        return members
    except (OSError, ValueError, TypeError) as exc:
        raise WorktreeError(
            f"invalid worktree manifest or membership: {workspace}: {exc}"
        ) from exc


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
    try:
        main_repo = _main_repo_for_worktree(worktree_path, timeout=bound(_GIT_TIMEOUT_S))
    except WorktreeError as exc:
        if str(exc) != f"not a git worktree: {worktree_path}":
            raise
        members = _workspace_members(Path(worktree_path))
        if members is None:
            raise
        try:
            for member in members:
                _remove_workspace_member(
                    member,
                    branch=branch,
                    delete_branch=delete_branch,
                    deadline=deadline,
                )
            _finish_workspace_cleanup(Path(worktree_path), members)
        except OSError as error:
            raise WorktreeError(f"could not update workspace cleanup metadata: {error}") from error
        return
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
