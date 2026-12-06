"""Working-copy snapshots: a checkout's uncommitted work, untracked files included, as a commit.

A capture seeds a private index from HEAD, asks ``git status`` which paths differ, adds them
within size limits, and commits the tree in the host's private store (see
:mod:`omnigent.host.workspace_git.snapshot_store`). Nothing is written into the checkout.
Captures run in the background; requests answer from the last published snapshot and never
wait for one.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from omnigent.host.workspace_git import snapshot_store
from omnigent.host.workspace_git.runner import (
    Deadline,
    GitError,
    GitOutput,
    GitProblem,
    GitRepository,
    failure,
)
from omnigent.host.workspace_git.snapshot_store import (
    SnapshotStore,
    SnapshotStores,
    StoreUnavailable,
)
from omnigent.runner.environment_filesystem import lstat_beneath

_logger = logging.getLogger(__name__)

SNAPSHOT_REF = "refs/omnigent/working-copy"
SNAPSHOT_MESSAGE = "Uncommitted changes"
# One capture's whole budget, every Git call included.
CAPTURE_BUDGET_S = 270.0
# Per file, and per capture in bytes and in paths, past which files are left out.
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
MAX_CAPTURE_PATHS = 100_000
# `git status` output kept at most; a longer listing makes a partial snapshot.
_STATUS_OUTPUT_BYTES = 128 * 1024 * 1024
# A published snapshot older than this is captured again on the next request.
REFRESH_AFTER_S = 30.0
_ZERO_OBJECT = "0" * 40


@dataclass(frozen=True)
class WorkingCopySnapshot:
    """One capture.

    :param head: HEAD when it was captured.
    :param commit: The snapshot commit, a child of ``head``; ``None`` for a clean working copy.
    :param captured_at: Unix time the capture finished.
    :param skipped_files: Changed or untracked files left out by the size limits.
    :param index_state: The checkout's index state when the capture started.
    """

    head: str
    commit: str | None
    captured_at: float
    skipped_files: int
    index_state: tuple[int, ...] | None


@dataclass(frozen=True)
class CapturePaths:
    """What a capture adds, and how many changed files the limits left out."""

    pathspec: bytes
    skipped: int


def capture_paths(
    status_output: bytes, top_level: Path, *, truncated: bool = False
) -> CapturePaths:
    """Turn ``status --porcelain=v1 -z`` records into the NUL-separated paths to add.

    A deleted tracked path, and an untracked nested repository (``dir/``), pass through, so
    ``add -A`` records the deletion or the gitlink. An untracked path gone since status listed
    it is dropped, since ``add`` fails on a path that matches nothing. A file over the
    per-file limit is left out, and so is everything once the capture reaches its byte or
    path limit, or a path reached through a symlinked directory.

    :param truncated: The output was cut at its cap, so its last record may be partial.
    """
    max_file_bytes, max_capture_bytes = MAX_FILE_BYTES, MAX_CAPTURE_BYTES
    max_capture_paths = MAX_CAPTURE_PATHS
    kept: list[bytes] = []
    skipped = 0
    total = 0
    records = status_output.split(b"\0")
    if truncated:
        records.pop()  # cut at the cap; a complete last record ends in NUL, leaving b""
    for record in records:
        if len(record) < 4:
            continue
        untracked = record[:2] == b"??"
        path = record[3:]
        if len(kept) >= max_capture_paths:
            skipped += 1
            continue
        if path.endswith(b"/"):
            directory = path.rstrip(b"/")
            if os.path.lexists(top_level / os.fsdecode(directory)):
                kept.append(directory)
            continue
        relative = os.fsdecode(path)
        found = lstat_beneath(top_level, relative)
        if found is None:
            if os.path.lexists(top_level / relative):
                skipped += 1  # reached through a symlinked directory
            elif not untracked:
                kept.append(path)  # a tracked file, deleted
            continue
        size = found.st_size if stat.S_ISREG(found.st_mode) else 0
        if size > max_file_bytes or total + size > max_capture_bytes:
            skipped += 1
            continue
        total += size
        kept.append(path)
    return CapturePaths(b"".join(item + b"\0" for item in kept), skipped)


def _index_state(git_directory: Path) -> tuple[int, ...] | None:
    try:
        found = os.stat(git_directory / "index")
    except OSError:
        return None
    return (found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


# A temporary or build file can vanish between ``status`` and ``add``; ``add`` is tried this
# many times, each with the paths that are still there.
_ADD_ATTEMPTS = 3


async def _add(
    store: GitRepository, status: GitOutput, top_level: Path, deadline: Deadline
) -> CapturePaths:
    """Add the paths ``status`` listed to the store's index; return what was added."""
    attempts = 0
    while True:
        paths = capture_paths(status.stdout, top_level, truncated=status.overflowed)
        if not paths.pathspec:
            return paths
        added = await store.run_unchecked(
            ["add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"],
            deadline=deadline,
            stdin=paths.pathspec,
            background=True,
        )
        if added.success:
            return paths
        # Git checks every path before it writes anything, so a failed add leaves the index.
        attempts += 1
        if "did not match any files" not in added.stderr or attempts == _ADD_ATTEMPTS:
            raise failure(added, "add")


class HeadMoved(Exception):
    """HEAD changed while the working copy was captured; the result is dropped."""


async def capture(
    checkout: GitRepository, store: GitRepository, deadline: Deadline
) -> WorkingCopySnapshot | None:
    """Capture the checkout's working copy into the store, or ``None`` without a first commit.

    :param checkout: Discovered at its top level, so status covers the whole working tree.
    :param store: :meth:`GitRepository.for_store` for this checkout.
    :raises HeadMoved: When HEAD moved during the capture.
    :raises GitError: When Git fails or the budget runs out.
    """
    index_state = _index_state(checkout.git_directory)
    head_output = await checkout.run_unchecked(
        ["rev-parse", "--verify", "-q", "--end-of-options", "HEAD^{commit}"],
        deadline=deadline,
        background=True,
    )
    if not head_output.success:
        return None
    head = head_output.stdout.decode().strip()
    index = Path(store.store_environment["GIT_INDEX_FILE"])
    with contextlib.suppress(FileNotFoundError):
        index.unlink()
    await store.run(["read-tree", head], deadline=deadline, background=True)
    status = await checkout.run_unchecked(
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            # Git never starts inside a submodule, whose own config the runner doesn't read.
            "--ignore-submodules=dirty",
            "--",
            ".",
        ],
        deadline=deadline,
        stdout_bytes=_STATUS_OUTPUT_BYTES,
        allow_partial=True,
        background=True,
    )
    if not status.success and not status.overflowed:
        raise GitError(GitProblem.FAILED, "git status failed")
    paths = await _add(store, status, checkout.top_level, deadline)
    tree = (await store.run(["write-tree"], deadline=deadline, background=True)).decode().strip()
    head_tree = (
        (await store.run(["rev-parse", f"{head}^{{tree}}"], deadline=deadline, background=True))
        .decode()
        .strip()
    )
    commit = None
    if tree != head_tree:
        commit = (
            (
                await store.run(
                    ["commit-tree", tree, "-p", head, "-m", SNAPSHOT_MESSAGE],
                    deadline=deadline,
                    background=True,
                )
            )
            .decode()
            .strip()
        )
    moved = await checkout.run_unchecked(
        ["rev-parse", "--verify", "-q", "--end-of-options", "HEAD^{commit}"],
        deadline=deadline,
        background=True,
    )
    if moved.stdout.decode().strip() != head:
        raise HeadMoved
    return WorkingCopySnapshot(
        head=head,
        commit=commit,
        captured_at=time.time(),
        skipped_files=paths.skipped + (1 if status.overflowed else 0),
        index_state=index_state,
    )


async def publish(
    store: GitRepository,
    snapshot: WorkingCopySnapshot,
    previous: WorkingCopySnapshot | None,
    deadline: Deadline,
) -> None:
    """Point the store's ref at the snapshot, then prune what earlier captures left.

    The ref's old value is read from the store itself, so a store made again since
    ``previous`` was published starts from no ref instead of failing every swap.
    """
    current = await store.run_unchecked(
        ["rev-parse", "--verify", "-q", "--end-of-options", SNAPSHOT_REF],
        deadline=deadline,
        background=True,
    )
    old = current.stdout.decode().strip() if current.success else ""
    if snapshot.commit is not None:
        await store.run(
            ["update-ref", SNAPSHOT_REF, snapshot.commit, old or _ZERO_OBJECT],
            deadline=deadline,
            background=True,
        )
    elif old:
        await store.run(
            ["update-ref", "-d", SNAPSHOT_REF, old], deadline=deadline, background=True
        )
    if previous is not None:
        await store.run(
            ["prune", f"--expire={int(previous.captured_at)}"], deadline=deadline, background=True
        )
    if snapshot_store.loose_objects(store.git_directory) > snapshot_store.LOOSE_OBJECTS_TO_PACK:
        await store.run(["repack", "-d", "-l", "-q"], deadline=deadline, background=True)


@dataclass
class _Checkout:
    """One checkout's latest snapshot and the capture in progress."""

    snapshot: WorkingCopySnapshot | None = None
    capturing: asyncio.Task[None] | None = None
    again: bool = False  # the index changed while a capture ran
    started_index: tuple[int, ...] | None = None  # the index state the running capture saw
    stale: bool = False  # an object the snapshot needs went missing
    failures: int = 0
    retry_after: float = 0.0  # after a failed capture, none starts before this
    store: GitRepository | None = field(default=None, repr=False)
    # The store the snapshot lives in; when it's made again, the snapshot is gone with it.
    store_record: SnapshotStore | None = field(default=None, repr=False)

    def drop_snapshot(self) -> None:
        self.snapshot = None
        self.store = None
        self.store_record = None


class WorkingCopySnapshots:
    """This host's snapshots, captured in the background as requests ask for them.

    :param stores: Where captures go.
    :param clock: Seconds, for tests.
    """

    def __init__(self, stores: SnapshotStores, clock: Callable[[], float] = time.time) -> None:
        self._stores = stores
        self._clock = clock
        self._checkouts: dict[Path, _Checkout] = {}

    def latest(self, checkout: GitRepository, workspace: Path) -> WorkingCopySnapshot | None:
        """The last published snapshot for ``checkout``, starting a capture when one is due.

        Never waits: before the first capture finishes there is no snapshot.
        """
        state = self._checkouts.setdefault(checkout.top_level, _Checkout())
        if self._due(state, checkout):
            if state.capturing is None or state.capturing.done():
                state.started_index = _index_state(checkout.git_directory)
                state.again = False
                state.capturing = asyncio.create_task(self._capture(state, checkout, workspace))
            elif _index_state(checkout.git_directory) != state.started_index:
                # Only a change since the running capture began needs another; a request
                # polling during a long first capture doesn't.
                state.again = True
        return state.snapshot

    def published(self, checkout: GitRepository) -> WorkingCopySnapshot | None:
        """The last published snapshot for ``checkout``, without starting a capture."""
        state = self._checkouts.get(checkout.top_level)
        return state.snapshot if state is not None else None

    def capturing(self, checkout: GitRepository) -> bool:
        """Whether a capture for ``checkout`` is running."""
        state = self._checkouts.get(checkout.top_level)
        return state is not None and state.capturing is not None and not state.capturing.done()

    def store_for(self, checkout: GitRepository) -> GitRepository | None:
        """The store a published snapshot of ``checkout`` lives in, while it passes its check.

        A store changed, or removed to make room for another, serves nothing until the next
        capture makes it again.
        """
        state = self._checkouts.get(checkout.top_level)
        if state is None or state.store is None or state.store_record is None:
            return None
        if not state.store_record.intact():
            state.stale = True
            return None
        return state.store

    def mark_stale(self, checkout: GitRepository) -> None:
        """An object the snapshot needs is gone, e.g. after a gc: capture again."""
        state = self._checkouts.get(checkout.top_level)
        if state is not None:
            state.stale = True

    def _due(self, state: _Checkout, checkout: GitRepository) -> bool:
        if self._clock() < state.retry_after:
            return False
        snapshot = state.snapshot
        if snapshot is None or state.stale:
            return True
        if snapshot.index_state != _index_state(checkout.git_directory):
            return True
        return self._clock() - snapshot.captured_at >= REFRESH_AFTER_S

    async def _capture(self, state: _Checkout, checkout: GitRepository, workspace: Path) -> None:
        # Status covers the whole working tree, whichever folder the request compared.
        checkout = dataclasses.replace(checkout, working_directory=checkout.top_level, prefix="")
        while True:
            deadline = Deadline(CAPTURE_BUDGET_S)
            try:
                store = await self._stores.store_for(checkout, workspace, deadline)
                if store is not state.store_record:
                    state.drop_snapshot()  # made again: the old snapshot's objects are gone
                    state.store_record = store
                repository = await GitRepository.for_store(
                    checkout, store.path, store.index, deadline
                )
                snapshot = await capture(checkout, repository, deadline)
                if snapshot is not None:
                    await publish(repository, snapshot, state.snapshot, deadline)
                    state.snapshot = snapshot
                    state.store = repository
                    state.stale = False
                    state.failures = 0
            except HeadMoved:
                state.again = True
            except (GitError, StoreUnavailable, OSError) as exc:
                state.failures += 1
                _logger.info("Working-copy capture failed: %s", type(exc).__name__)
                if isinstance(exc, GitError) and snapshot_store.is_missing_object_error(exc):
                    self._stores.forget(checkout.top_level)
                    state.drop_snapshot()
                # The last snapshot stays; the next capture waits a refresh interval.
                state.retry_after = self._clock() + REFRESH_AFTER_S
                return
            if not state.again:
                return
            state.again = False
            state.started_index = _index_state(checkout.git_directory)
