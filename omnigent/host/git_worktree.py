"""Host-side git worktree operations for session-start worktrees.

Runs ``git`` (via argv lists, never a shell) on the host in response to
``host.create_worktree`` / ``host.remove_worktree`` frames. Branch names
are validated against git ref-format rules before reaching argv. See
designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping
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
# failed create's new branch or pinned checkout, so even the failure reply arrives
# within the budget.
_ROLLBACK_RESERVE_FRACTION: float = 0.25

# ``(deadline, budget_s)`` of the create running in this context. Every git
# command it runs, metadata included, is cut off at that time.monotonic() deadline.
_CREATE_DEADLINE: ContextVar[tuple[float, float] | None] = ContextVar(
    "_CREATE_DEADLINE", default=None
)

# Git's per-file checkout write error, e.g. on a full disk; it names no cause.
_UNWRITABLE_FILE_PREFIX: str = "error: unable to write file "

# Max directory-collision suffixes (``-2`` .. ``-N``) before giving up.
_MAX_DIR_COLLISION_SUFFIX: int = 50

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


def _git_environment() -> dict[str, str]:
    """Return the environment git commands run with."""
    # Keep failure diagnostics stable for repository classification, and
    # fail a credential prompt at once instead of holding the create budget.
    return {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}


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
        env={**_git_environment(), **(extra_env or {})},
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
    detail = _summarize_unwritable_files(result.stderr.strip())
    suffix = f": {detail}" if detail else ""
    return WorktreeError(f"{label} (exit {result.returncode}){suffix}")


def _summarize_unwritable_files(detail: str) -> str:
    """Collapse git's per-file write errors into one line that names a likely cause.

    A checkout that runs out of disk space reports ``unable to write file`` for
    every file without saying why, burying the rest of git's message.

    :param detail: Stripped git stderr.
    :returns: ``detail`` with the write errors after the first one removed.
    """
    lines = detail.splitlines()
    unwritable = [
        index for index, line in enumerate(lines) if line.startswith(_UNWRITABLE_FILE_PREFIX)
    ]
    if not unwritable:
        return detail
    others = len(unwritable) - 1
    summary = lines[unwritable[0]]
    if others:
        summary += f" (and {others} other file{'' if others == 1 else 's'})"
    lines[unwritable[0]] = f"{summary}; the disk may be full"
    duplicates = set(unwritable[1:])
    return "\n".join(line for index, line in enumerate(lines) if index not in duplicates)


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


def _create_marker_key(branch_name: str) -> str:
    """The config key that marks a branch as made by a create still in progress."""
    return f"branch.{branch_name}.omnigent-create"


def _create_branch(repo_path: str, branch_name: str, base_branch: str | None) -> tuple[str, str]:
    """Create ``branch_name`` as ``git worktree add -b`` would, marked as this create's.

    :param repo_path: Selected checkout whose ``HEAD`` is the default start point.
    :param branch_name: Branch to create, e.g. ``"worktree-1a2b3c4d"``.
    :param base_branch: Start point, e.g. ``"origin/main"``; ``None`` uses ``HEAD``.
    :returns: The commit the start point resolved to before the branch existed, so
        another command moving the new branch cannot change it, and the marker left
        in the branch's config. ``git branch -d`` removes that config, so a branch
        deleted and made again no longer carries the marker.
    :raises WorktreeError: If git cannot resolve the start point or create the branch.
    """
    start = base_branch or "HEAD"
    resolved = _run_git(
        ["rev-parse", "--verify", "--end-of-options", f"{start}^{{commit}}"], cwd=repo_path
    )
    if resolved.returncode != 0:
        raise _git_error("could not resolve the branch start point", resolved)
    marker = uuid.uuid4().hex
    # Marked first: marking afterwards could mark a branch that had just replaced this one.
    marked = _run_git(["config", _create_marker_key(branch_name), marker], cwd=repo_path)
    if marked.returncode != 0:
        raise _git_error("could not mark the new branch", marked)
    created = _run_git(["branch", "--end-of-options", branch_name, start], cwd=repo_path)
    if created.returncode != 0:
        _clear_create_marker(repo_path, branch_name, marker)
        raise _git_error("could not create branch", created)
    return resolved.stdout.strip(), marker


def _clear_create_marker(repo_path: str, branch_name: str, marker: str) -> None:
    """Remove this create's marker from a branch's config, if it is still there.

    :param repo_path: Any checkout of the repository.
    :param branch_name: The branch :func:`_create_branch` marked.
    :param marker: The marker :func:`_create_branch` returned; another create's is left alone.
    """
    try:
        _run_git(
            ["config", "--unset", _create_marker_key(branch_name), f"^{marker}$"], cwd=repo_path
        )
    except WorktreeError:
        _logger.warning("Could not clear the create marker of %s", branch_name, exc_info=True)


def _delete_unused_branch(
    repo_root: str, branch_name: str, created_commit: str, marker: str, *, deadline: float
) -> None:
    """Delete a branch this create made after its ``git worktree add`` failed.

    Git keeps the branch when populating the worktree fails, so a retry with the
    same name would be refused. A ref transaction locks the branch while it is
    checked and its config removed, so other git commands cannot move, replace or
    recreate it meanwhile, and a ``git worktree add`` checking it out fails. The
    branch is kept if it no longer points at ``created_commit``, no longer carries
    ``marker``, is now a symbolic ref, or a worktree has it checked out. A worktree
    that took the branch without checking it out gets it back. Failures are logged;
    the add error is what the caller reports.

    :param repo_root: Main work-tree root, e.g. ``"/Users/alice/myrepo"``.
    :param branch_name: The branch :func:`_create_branch` made, e.g. ``"worktree-1a2b3c4d"``.
    :param created_commit: The commit :func:`_create_branch` returned.
    :param marker: The marker :func:`_create_branch` returned.
    :param deadline: :func:`time.monotonic` value by which the create must reply.
    """
    removed_config: list[tuple[str, str]] = []
    try:
        timeout = _rollback_timeout(deadline, _GIT_TIMEOUT_S)
        with subprocess.Popen(
            ["git", "update-ref", "--stdin"],
            cwd=repo_root,
            env=_git_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as transaction:
            # Ending git also ends a blocked read; on POSIX, git removes its locks on SIGTERM.
            watchdog = threading.Timer(timeout, transaction.terminate)
            watchdog.start()
            try:
                outcome, reason = _delete_branch_if_unused(
                    transaction,
                    repo_root,
                    branch_name,
                    created_commit,
                    marker,
                    removed_config,
                    ends_at=time.monotonic() + timeout,
                )
            finally:
                watchdog.cancel()
        if outcome == "commit: ok\n":
            _restore_branch_if_taken(repo_root, branch_name, created_commit, removed_config)
    except (OSError, WorktreeError):
        _logger.warning(
            "Could not delete branch %s after a failed add", branch_name, exc_info=True
        )
        return
    if outcome != "commit: ok\n":
        _logger.warning("Kept branch %s after a failed add: %s", branch_name, reason)


def _restore_branch_if_taken(
    repo_root: str, branch_name: str, created_commit: str, removed_config: list[tuple[str, str]]
) -> None:
    """Give a just-deleted branch back to a worktree that took it during the cleanup.

    ``git worktree add --no-checkout`` doesn't take the branch's lock, so it can
    register the branch after the cleanup's check and before the deletion.

    :param repo_root: Main work-tree root, e.g. ``"/Users/alice/myrepo"``.
    :param branch_name: The branch the cleanup deleted.
    :param created_commit: The commit it pointed at.
    :param removed_config: The ``(key, value)`` config entries the cleanup removed.
    :raises WorktreeError: If git cannot list the worktrees.
    """
    if all(worktree.branch != branch_name for worktree in list_worktrees(repo_path=repo_root)):
        return
    # The all-zero old value creates the branch only if nothing has made it again since.
    restored = _run_git(
        ["update-ref", f"refs/heads/{branch_name}", created_commit, "0" * len(created_commit)],
        cwd=repo_root,
    )
    if restored.returncode != 0:
        return
    for key, value in removed_config:
        _run_git(["config", key, value], cwd=repo_root)
    _logger.warning("Restored branch %s: a worktree took it during the cleanup", branch_name)


def _delete_branch_if_unused(
    transaction: subprocess.Popen[str],
    repo_root: str,
    branch_name: str,
    created_commit: str,
    marker: str,
    removed_config: list[tuple[str, str]],
    *,
    ends_at: float,
) -> tuple[str, str]:
    """Run a ``git update-ref --stdin`` session that deletes an unused branch.

    :param transaction: The running ``git update-ref --stdin`` process.
    :param repo_root: Main work-tree root, e.g. ``"/Users/alice/myrepo"``.
    :param branch_name: Branch to delete, e.g. ``"worktree-1a2b3c4d"``.
    :param created_commit: The commit the branch must still point at.
    :param marker: The create's marker the branch's config must still carry.
    :param removed_config: Receives the ``(key, value)`` config entries removed with the branch,
        other than the marker.
    :param ends_at: :func:`time.monotonic` value by which the session must end.
    :returns: git's remaining stdout (``"commit: ok\n"`` once deleted) and why the branch
        was kept otherwise.
    :raises WorktreeError: If checking the branch fails.
    """
    if transaction.stdin is None or transaction.stdout is None:
        raise WorktreeError("git update-ref --stdin has no pipes")
    ref = f"refs/heads/{branch_name}"
    transaction.stdin.write(f"start\noption no-deref\ndelete {ref} {created_commit}\nprepare\n")
    transaction.stdin.flush()
    ending, kept = "", "git update-ref ended before deleting it"
    # From "prepare: ok" until the session ends, git holds the branch's ref lock.
    if [transaction.stdout.readline(), transaction.stdout.readline()] == [
        "start: ok\n",
        "prepare: ok\n",
    ]:
        symbolic = _run_git(["symbolic-ref", "--quiet", ref], cwd=repo_root).returncode == 0
        section = f"branch.{branch_name}"
        marker_key = _create_marker_key(branch_name)
        config = _run_git(["config", "--null", "--get-regexp", r"^branch\."], cwd=repo_root)
        entries = [
            (key, value)
            for key, _, value in (entry.partition("\n") for entry in config.stdout.split("\0"))
            # git lowercases a key's first and last parts, never the branch name between them.
            if key.startswith(f"{section}.") and "." not in key[len(section) + 1 :]
        ]
        if (marker_key, marker) not in entries:
            kept = "another command has made it again"
        elif not symbolic and all(
            worktree.branch != branch_name for worktree in list_worktrees(repo_path=repo_root)
        ):
            removed_config.extend(entry for entry in entries if entry[0] != marker_key)
            _run_git(["config", "--remove-section", section], cwd=repo_root)
            ending = "commit\n"
        else:
            kept = "it is checked out or no longer a plain branch"
    # A session that ends without "commit" aborts and releases the lock.
    try:
        # A hook's leftover process can hold git's stderr open after git exits.
        outcome, error = transaction.communicate(
            ending, timeout=max(0.0, ends_at - time.monotonic())
        )
    except subprocess.TimeoutExpired as exc:
        transaction.kill()
        partial = exc.stdout.decode() if isinstance(exc.stdout, bytes) else exc.stdout or ""
        return partial, kept
    return outcome, error.strip() or kept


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
    creates the branch and runs ``git worktree add`` (fetching once if ``base_branch``
    isn't locally resolvable). With ``existing_branch`` the branch must
    already exist and not be checked out in any live worktree; stale
    registrations (a worktree whose directory was deleted from disk)
    are pruned first, and the branch is checked out without being
    created — the recreate path for a deleted worktree.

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
        create may need rolling back (a new branch or a pinned checkout), those
        commands stop early so the rollback also finishes within ``timeout_s``.
        ``None`` uses :data:`WORKTREE_CREATE_BUDGET_S`.
    :returns: The worktree root, branch, and relocated selected directory.
    :raises WorktreeError: If the branch name is invalid, the path is
        not a git repo, the base ref can't be resolved, the branch can't
        be created (e.g. it already exists), or ``git worktree add`` fails
        (e.g. the branch is missing or still checked out in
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
    # A failed create's new branch or pinned checkout is rolled back inside the same budget.
    work_deadline = deadline
    if relative_directory or not existing_branch:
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

    # --end-of-options: treat the branch as a rev, never a git flag (argv-only, no shell).
    add_args = ["worktree", "add", str(worktree_path), "--end-of-options", branch_name]
    created: tuple[str, str] | None = None
    if not existing_branch:
        # Creating the branch first shows it is this request's to delete if the add fails.
        created = _create_branch(repo_path, branch_name, base_branch)
        if validated_commit is not None:
            # The branch already tracks the requested ref; the pinned commit is checked out below.
            add_args.insert(2, "--no-checkout")
    try:
        result = _run_git_within_budget(
            add_args, cwd=repo_path, deadline=work_deadline, budget_s=budget_s
        )
        if result.returncode != 0:
            raise _git_error("git worktree add failed", result)
    except WorktreeError:
        if created is not None:
            # The cleanup may use the reserve kept back for it.
            _CREATE_DEADLINE.set((deadline, budget_s))
            _delete_unused_branch(repo_root, branch_name, *created, deadline=deadline)
        raise
    finally:
        if created is not None:
            # The add has settled, so the branch is no longer this create's to delete.
            _clear_create_marker(repo_root, branch_name, created[1])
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
