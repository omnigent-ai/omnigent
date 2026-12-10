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
import itertools
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Sequence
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
    StoresBusy,
    StoreUnavailable,
    reachable_by_sandboxes,
)
from omnigent.host.workspace_git.snapshot_subscriptions import (
    MAX_SUBSCRIPTIONS_PER_CHECKOUT,
    MAX_SUBSCRIPTIONS_PER_HOST,
    CaptureHandle,
    CapturePhase,
    CaptureProblem,
    CaptureUpdate,
    Subscription,
)
from omnigent.runner.environment_filesystem import lstat_beneath

_logger = logging.getLogger(__name__)

SNAPSHOT_REF = "refs/omnigent/working-copy"
SNAPSHOT_MESSAGE = "Uncommitted changes"
# One capture's whole budget, every Git call included. On a cold disk, `git status` of a
# very large checkout alone can take minutes; captures hold background slots, not requests.
CAPTURE_BUDGET_S = 900.0
# Times a capture runs again because HEAD moved or the index changed while it ran.
MAX_RERUNS = 3
# After a capture runs out of time, the wait before the next doubles up to this.
MAX_TIMEOUT_BACKOFF_S = 1800.0
# Doublings counted at most, far past where the wait reaches its cap.
_MAX_DOUBLINGS = 32
# Per file, and per capture in bytes and in paths, past which files are left out.
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
MAX_CAPTURE_PATHS = 100_000
# `git status` output kept at most; a longer listing makes a partial snapshot.
_STATUS_OUTPUT_BYTES = 128 * 1024 * 1024
# A published snapshot older than this is captured again on the next request.
REFRESH_AFTER_S = 30.0
# An asked-for capture within this of the last one answers with that one instead.
REUSE_WITHIN_S = 10.0
# After a failure other than a timeout, an asked-for capture may skip the wait this often.
RETRY_BYPASS_INTERVAL_S = 5.0


@dataclass(frozen=True)
class WorkingCopySnapshot:
    """One capture.

    :param head: HEAD when it was captured.
    :param commit: The snapshot commit, a child of ``head``; ``None`` for a clean working copy.
    :param captured_at: Unix time the capture finished.
    :param skipped_files: Changed or untracked files left out by the size limits.
    :param index_state: The checkout's index state when the capture started.
    :param nested_repositories: Untracked repositories inside the checkout, relative to its
        top level; a listing of a folder holding one refuses, as the live listing does.
    :param skipped_paths: Those files' paths from the top level, up to
        :data:`MAX_SKIPPED_PATHS` of them.
    """

    head: str
    commit: str | None
    captured_at: float
    skipped_files: int
    index_state: tuple[int, ...] | None
    nested_repositories: tuple[str, ...] = ()
    skipped_paths: tuple[str, ...] = ()

    def skipped_under(self, prefix: str) -> int:
        """The files left out under ``prefix``, a folder ending in ``/``, or ``""`` for all.

        A file whose path wasn't kept could be anywhere, so it counts for every folder.
        """
        if not prefix:
            return self.skipped_files
        unnamed = self.skipped_files - len(self.skipped_paths)
        return unnamed + sum(path.startswith(prefix) for path in self.skipped_paths)


@dataclass(frozen=True)
class CapturePaths:
    """What a capture writes into its private index, decided from the disk, not from status.

    :param added: Paths on disk as a file, symlink or repository, to record.
    :param removed: Every other listed path, whose entry HEAD may have.
    :param skipped: Changed files the limits left out, or that couldn't be read.
    :param skipped_paths: Their paths, up to :data:`MAX_SKIPPED_PATHS`.
    """

    added: list[bytes]
    removed: list[bytes]
    skipped: int
    nested_repositories: tuple[str, ...] = ()
    skipped_paths: list[bytes] = field(default_factory=list)


def capture_paths(
    status_output: bytes, top_level: Path, *, truncated: bool = False
) -> CapturePaths:
    """Sort the paths ``status --porcelain=v1 -z`` listed by what's on disk now.

    Status only says which paths may differ from HEAD; its codes describe the checkout's own
    index, which the capture never uses. A path that is a file, a symlink, or a repository
    (an untracked ``dir/`` or a submodule, recorded as a gitlink) is added. Anything else,
    whether deleted, replaced by a directory, reached through a symlinked directory, or a
    special file, is removed, which leaves nothing if HEAD never had it. A file over the
    per-file limit or unreadable is left out, and so is everything past the capture's byte
    or path limit.

    :param truncated: The output was cut at its cap, so its last record may be partial.
    """
    max_file_bytes, max_capture_bytes = MAX_FILE_BYTES, MAX_CAPTURE_BYTES
    max_capture_paths = MAX_CAPTURE_PATHS
    added: list[bytes] = []
    removed: list[bytes] = []
    skipped_paths: list[bytes] = []
    skipped = 0
    total = 0
    records = status_output.split(b"\0")
    if truncated:
        records.pop()  # cut at the cap; a complete last record ends in NUL, leaving b""
    nested: list[str] = []
    for record in records:
        if record[:3] == b"?? " and record.endswith(b"/"):
            # With every untracked file listed, only a nested repository is listed as ``dir/``.
            nested.append(os.fsdecode(record[3:-1]))
        path = record[3:].rstrip(b"/")  # an untracked repository is listed as ``dir/``
        if len(record) < 4 or not path:
            continue
        if len(added) + len(removed) >= max_capture_paths:
            skipped += 1
            _keep_skipped(skipped_paths, path)
            continue
        relative = os.fsdecode(path)
        found = lstat_beneath(top_level, relative)
        if found is None:
            removed.append(path)  # gone, or beyond a symlink, where Git sees no file either
        elif stat.S_ISLNK(found.st_mode):
            added.append(path)  # recorded as a link; its target is never read
        elif stat.S_ISDIR(found.st_mode):
            if os.path.lexists(top_level / relative / ".git"):
                added.append(path)
            else:
                removed.append(path)  # status lists the files inside on their own
        elif not stat.S_ISREG(found.st_mode):
            removed.append(path)  # a fifo, socket or device, which Git can't record
        elif (
            found.st_size > max_file_bytes
            or total + found.st_size > max_capture_bytes
            or not os.access(top_level / relative, os.R_OK)
        ):
            skipped += 1  # over a limit, or unreadable, which would fail the whole add
            _keep_skipped(skipped_paths, path)
        else:
            total += found.st_size
            added.append(path)
    return CapturePaths(
        added, removed, skipped, nested_repositories=tuple(nested), skipped_paths=skipped_paths
    )


# Paths a capture names among those it left out; past this they're only counted.
MAX_SKIPPED_PATHS = 10_000


def _keep_skipped(kept: list[bytes], path: bytes) -> None:
    if len(kept) < MAX_SKIPPED_PATHS:
        kept.append(path)


def _index_state(git_directory: Path) -> tuple[int, ...] | None:
    try:
        found = os.stat(git_directory / "index")
    except OSError:
        return None
    return (found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


# Paths Git may refuse in one capture before the capture fails instead; each costs about one
# more update-index call.
MAX_REFUSED_PATHS = 64
_REFUSED_PATH = re.compile(r"^fatal: Unable to process path (.*)$", re.MULTILINE)
# What update-index prints for a path it leaves out yet succeeds, e.g. a symlinked .gitmodules.
_IGNORED_PATH = re.compile(r"^Ignoring path (.*)$", re.MULTILINE)


async def _update_index(
    store: GitRepository,
    options: Sequence[str],
    paths: list[bytes],
    refused: list[bytes],
    deadline: Deadline,
) -> None:
    """Run ``update-index`` on ``paths``, leaving out each path Git refuses.

    A refused batch writes nothing, so it can be tried again without the refused path. Git
    names that path in its last line, which lets one more call drop it; when it names none
    of them, the batch is halved until each refused path is alone. Nothing is asked of Git
    in advance about a path, so no rule here has to predict which paths it accepts.

    :param refused: Where refused paths are collected, across calls.
    :raises GitError: When more than :data:`MAX_REFUSED_PATHS` are refused, which a fault
        of the store rather than of any path, such as a full disk, also ends in.
    """
    pending = [paths]
    while pending:
        batch = pending.pop()
        if not batch:
            continue
        output = await store.run_unchecked(
            ["update-index", "-z", *options, "--stdin"],
            deadline=deadline,
            stdin=b"".join(path + b"\0" for path in batch),
            background=True,
        )
        if output.success:
            # Left out though the batch succeeded: counted like a refusal, never retried.
            refused += [batch[i] for i in _named_paths(_IGNORED_PATH, output.stderr, batch)]
            continue
        named = _named_path(output.stderr, batch)
        if named is None and len(batch) > 1:
            middle = len(batch) // 2
            pending += [batch[middle:], batch[:middle]]  # the first half runs first
            continue
        position = named or 0
        refused.append(batch[position])
        if len(refused) > MAX_REFUSED_PATHS:
            raise failure(output, "update-index")
        pending.append(batch[:position] + batch[position + 1 :])


def _named_paths(pattern: re.Pattern[str], stderr: str, batch: list[bytes]) -> list[int]:
    """The positions in ``batch`` of each path Git's output names in ``pattern``'s lines."""
    names = set(pattern.findall(stderr))
    return [i for i, path in enumerate(batch) if path.decode("utf-8", "replace") in names]


def _named_path(stderr: str, batch: list[bytes]) -> int | None:
    """The position in ``batch`` of the one path Git's error names, if it names exactly one."""
    if len(_REFUSED_PATH.findall(stderr)) != 1:
        return None
    named = _named_paths(_REFUSED_PATH, stderr, batch)
    return named[0] if len(named) == 1 else None


async def _write_index(
    store: GitRepository, status: GitOutput, top_level: Path, deadline: Deadline
) -> CapturePaths:
    """Record the listed paths in the store's private index, as they are on disk.

    ``update-index`` takes paths, not pathspecs, so no path can fail to match: a removal
    HEAD never had is a no-op, and a file gone between the check and the add is removed.
    Removals go first, so a file that became a directory, or the reverse, never collides.
    A path Git refuses anyway, such as a repository with no commit, keeps HEAD's entry and
    is counted as skipped. Git never runs inside a nested repository to find out first.
    """
    # Each path is opened component by component; up to 100,000 of them stay off the loop.
    paths = await asyncio.to_thread(
        capture_paths, status.stdout, top_level, truncated=status.overflowed
    )
    refused: list[bytes] = []
    await _update_index(store, ["--force-remove"], paths.removed, refused, deadline)
    await _update_index(store, ["--add", "--remove", "--replace"], paths.added, refused, deadline)
    if refused:
        _logger.info("Git refused %d paths of a working-copy capture", len(refused))
    kept = paths.skipped_paths + refused[: max(MAX_SKIPPED_PATHS - len(paths.skipped_paths), 0)]
    return dataclasses.replace(paths, skipped=paths.skipped + len(refused), skipped_paths=kept)


class HeadMoved(Exception):
    """HEAD changed while the working copy was captured; the result is dropped."""


def _ignore_phase(_phase: CapturePhase) -> None:
    return None


def _ignore_head(_head: str) -> None:
    return None


async def capture(
    checkout: GitRepository,
    store: GitRepository,
    deadline: Deadline,
    previous: WorkingCopySnapshot | None = None,
    *,
    progress: Callable[[CapturePhase], None] = _ignore_phase,
    on_head: Callable[[str], None] = _ignore_head,
) -> WorkingCopySnapshot | None:
    """Capture the checkout's working copy into the store, or ``None`` without a first commit.

    :param checkout: Discovered at its top level, so status covers the whole working tree.
    :param store: :meth:`GitRepository.for_store` for this checkout.
    :param previous: The last snapshot in this store; when nothing changed since, its commit
        is the result again, so listings made from it stay current.
    :param progress: Told each step as it starts, for callers following the capture.
    :param on_head: Told the HEAD this capture is of, once it's read.
    :raises HeadMoved: When HEAD moved during the capture.
    :raises GitError: When Git fails or the budget runs out.
    """
    index_state = _index_state(checkout.git_directory)
    progress(CapturePhase.READING_HEAD)
    head_output = await checkout.run_unchecked(
        ["rev-parse", "--verify", "-q", "--end-of-options", "HEAD^{commit}"],
        deadline=deadline,
        background=True,
    )
    if not head_output.success:
        return None
    head = head_output.stdout.decode().strip()
    on_head(head)
    index = Path(store.store_environment["GIT_INDEX_FILE"])
    with contextlib.suppress(FileNotFoundError):
        index.unlink()
    await store.run(["read-tree", head], deadline=deadline, background=True)
    progress(CapturePhase.SCANNING)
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
    progress(CapturePhase.RECORDING)
    paths = await _write_index(store, status, checkout.top_level, deadline)
    progress(CapturePhase.PUBLISHING)
    tree = (await store.run(["write-tree"], deadline=deadline, background=True)).decode().strip()
    head_tree = (
        (await store.run(["rev-parse", f"{head}^{{tree}}"], deadline=deadline, background=True))
        .decode()
        .strip()
    )
    commit = None
    if tree != head_tree:
        commit = await _unchanged_commit(store, previous, head, tree, deadline)
    if tree != head_tree and commit is None:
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
        skipped_paths=tuple(os.fsdecode(path) for path in paths.skipped_paths),
        index_state=index_state,
        nested_repositories=paths.nested_repositories,
    )


async def _unchanged_commit(
    store: GitRepository,
    previous: WorkingCopySnapshot | None,
    head: str,
    tree: str,
    deadline: Deadline,
) -> str | None:
    """``previous``'s commit, if it has the same parent and tree as a new one would."""
    if previous is None or previous.commit is None or previous.head != head:
        return None
    found = await store.run_unchecked(
        ["rev-parse", "--verify", "-q", "--end-of-options", f"{previous.commit}^{{tree}}"],
        deadline=deadline,
        background=True,
    )
    return previous.commit if found.success and found.stdout.decode().strip() == tree else None


# Snapshots kept readable after a newer one is published, for listings a client still shows.
KEPT_SNAPSHOTS = 3
_KEPT_REFS = "refs/omnigent/kept/"


async def publish(
    store: GitRepository,
    snapshot: WorkingCopySnapshot,
    previous: WorkingCopySnapshot | None,
    deadline: Deadline,
    kept: Sequence[str] = (),
) -> list[str]:
    """Point the store's ref at the snapshot, then prune what earlier captures left.

    The ref's old value is read from the store itself, so a store made again since
    ``previous`` was published starts from no ref instead of failing every swap. The newest
    :data:`KEPT_SNAPSHOTS` commits each keep a ref of their own, so pruning leaves them
    readable for a listing that named one.

    :param kept: The snapshot commits kept so far, newest first.
    :returns: Those kept now, newest first.
    """
    current = await store.run_unchecked(
        ["rev-parse", "--verify", "-q", "--end-of-options", SNAPSHOT_REF],
        deadline=deadline,
        background=True,
    )
    old = current.stdout.decode().strip() if current.success else ""
    if snapshot.commit is not None:
        await store.run(
            # No ref yet: the all-zero name, as long as the store's object names.
            ["update-ref", SNAPSHOT_REF, snapshot.commit, old or "0" * len(snapshot.commit)],
            deadline=deadline,
            background=True,
        )
    elif old:
        await store.run(
            ["update-ref", "-d", SNAPSHOT_REF, old], deadline=deadline, background=True
        )
    newest = [snapshot.commit] if snapshot.commit is not None else []
    kept_now = [*newest, *(commit for commit in kept if commit not in newest)]
    for commit in newest:
        await store.run(
            ["update-ref", _KEPT_REFS + commit, commit], deadline=deadline, background=True
        )
    for commit in kept_now[KEPT_SNAPSHOTS:]:
        await store.run(
            ["update-ref", "-d", _KEPT_REFS + commit], deadline=deadline, background=True
        )
    kept_now = kept_now[:KEPT_SNAPSHOTS]
    if previous is not None:
        await store.run(
            ["prune", f"--expire={int(previous.captured_at)}"], deadline=deadline, background=True
        )
    loose = await asyncio.to_thread(snapshot_store.loose_objects, store.git_directory)
    if loose > snapshot_store.LOOSE_OBJECTS_TO_PACK:
        await store.run(["repack", "-d", "-l", "-q"], deadline=deadline, background=True)
    return kept_now


@dataclass
class _Checkout:
    """One checkout's latest snapshot and the capture in progress."""

    snapshot: WorkingCopySnapshot | None = None
    capturing: asyncio.Task[None] | None = None
    again: bool = False  # the index changed while a capture ran
    started_index: tuple[int, ...] | None = None  # the index state the running capture saw
    stale: bool = False  # captured again on the next request, e.g. the store changed
    # Objects went missing: refs the store keeps may name them, so it's made again.
    objects_missing: bool = False
    failures: int = 0
    timeouts: int = 0  # captures in a row that ran out of time
    retry_after: float = 0.0  # after a failed capture, none starts before this
    # When the last capture finished, published or with no commit to capture, for reuse.
    finished_at: float | None = None
    store: GitRepository | None = field(default=None, repr=False)
    # The store the snapshot lives in; when it's made again, the snapshot is gone with it.
    store_record: SnapshotStore | None = field(default=None, repr=False)
    # Snapshot commits the store still has, newest first, for listings made from them.
    kept: list[str] = field(default_factory=list)
    # The running capture, for callers following it.
    capture_id: str = ""
    run_started_at: float = 0.0
    run_head: str | None = None  # ``None`` until the capture has read HEAD
    phase: CapturePhase = CapturePhase.QUEUED
    subscriptions: list[Subscription] = field(default_factory=list)
    last_problem: CaptureProblem = CaptureProblem.GIT_FAILED
    last_bypass: float = float("-inf")  # when an asked-for capture last skipped the wait
    still_changing: bool = False  # the last capture stopped at its rerun cap, not failed

    def running(self) -> bool:
        return self.capturing is not None and not self.capturing.done()

    def update(self, subscription: Subscription, phase: CapturePhase, **details: object) -> None:
        """Tell ``subscription`` the running capture's state."""
        subscription.put(
            CaptureUpdate(
                self.capture_id,
                phase,
                joined=subscription.joined,
                started_at=self.run_started_at,
                **details,  # ty: ignore[invalid-argument-type]
            )
        )

    def tell(self, phase: CapturePhase, **details: object) -> None:
        """Tell every subscription still waiting."""
        for subscription in self.subscriptions:
            self.update(subscription, phase, **details)

    def drop_snapshot(self) -> None:
        self.snapshot = None
        self.finished_at = None
        self.store = None
        self.store_record = None
        self.kept = []


def _retry_wait(timeouts: int) -> float:
    """The wait before the next capture: a refresh interval, doubled for each timeout in a row."""
    if timeouts == 0:
        return REFRESH_AFTER_S
    # Saturated before the power, which overflows a float after about 1,000 timeouts.
    doublings = min(timeouts - 1, _MAX_DOUBLINGS)
    return min(REFRESH_AFTER_S * 2**doublings, MAX_TIMEOUT_BACKOFF_S)


class WorkingCopySnapshots:
    """This host's snapshots, captured in the background as requests ask for them.

    :param stores: Where captures go.
    :param clock: Seconds, for tests.
    """

    def __init__(self, stores: SnapshotStores, clock: Callable[[], float] = time.time) -> None:
        self._stores = stores
        self._clock = clock
        self._checkouts: dict[Path, _Checkout] = {}
        self._capture_ids = itertools.count(1)
        self._closed = False  # shutting down: no capture starts, no caller is let in

    def latest(self, checkout: GitRepository, workspace: Path) -> WorkingCopySnapshot | None:
        """The last published snapshot for ``checkout``, starting a capture when one is due.

        Never waits: before the first capture finishes there is no snapshot.
        """
        state = self._checkouts.setdefault(checkout.top_level, _Checkout())
        if self._due(state, checkout):
            if not state.running():
                self._start(state, checkout, workspace)
            elif _index_state(checkout.git_directory) != state.started_index:
                # Only a change since the running capture began needs another; a request
                # polling during a long first capture doesn't.
                state.again = True
        return state.snapshot

    async def request_capture(self, checkout: GitRepository, workspace: Path) -> CaptureHandle:
        """Join the running capture of ``checkout``, or start one, to follow it to its end.

        The running capture answers when it started from this request's index state and
        HEAD; otherwise one follow-up runs after it, which the handle follows too. With no
        capture running, one that finished under :data:`REUSE_WITHIN_S` ago answers instead,
        even if its store was removed since; a listing then reads it as pending and captures
        again. The wait after a failure is kept: after a timeout always, otherwise skipped at
        most once per :data:`RETRY_BYPASS_INTERVAL_S`. A checkout still changing after the
        rerun cap answers with its last snapshot until its wait ends.
        """
        if self._closed:
            return _answer(CapturePhase.FAILED, problem=CaptureProblem.UNAVAILABLE)
        state = self._checkouts.setdefault(checkout.top_level, _Checkout())
        path = self._stores.path_for(checkout.top_level)
        if await asyncio.to_thread(reachable_by_sandboxes, path, workspace):
            return _answer(CapturePhase.FAILED, problem=CaptureProblem.UNAVAILABLE)
        if self._closed:  # shut down during the check: the store may be gone
            return _answer(CapturePhase.FAILED, problem=CaptureProblem.UNAVAILABLE)
        if self._reusable(state, checkout.top_level):
            # A capture finished seconds ago: answer with it, without running Git.
            return _answer(CapturePhase.DONE, snapshot=state.snapshot, reused=True)
        index_state = _index_state(checkout.git_directory)
        head = await _head(checkout)
        if self._closed:  # shut down while HEAD was read
            return _answer(CapturePhase.FAILED, problem=CaptureProblem.UNAVAILABLE)
        # Counted after the awaits: from here on nothing yields before the caller subscribes.
        open_on_host = sum(len(each.subscriptions) for each in self._checkouts.values())
        if (
            len(state.subscriptions) >= MAX_SUBSCRIPTIONS_PER_CHECKOUT
            or open_on_host >= MAX_SUBSCRIPTIONS_PER_HOST
        ):
            return _answer(CapturePhase.FAILED, problem=CaptureProblem.BUSY)
        if state.running():
            subscription = Subscription(index_state, head, joined=True)
            if index_state != state.started_index or state.run_head not in (None, head):
                subscription.needs_follow_up = True
                state.again = True
            return self._subscribe(state, subscription)
        now = self._clock()
        if now < state.retry_after:
            if state.timeouts:
                return _answer(
                    CapturePhase.FAILED,
                    problem=CaptureProblem.TIMED_OUT,
                    retry_at=state.retry_after,
                )
            if state.still_changing:
                # It kept changing through every rerun: the last snapshot, until the wait ends.
                return _answer(CapturePhase.DONE, snapshot=state.snapshot, reused=True)
            if now - state.last_bypass < RETRY_BYPASS_INTERVAL_S:
                return _answer(CapturePhase.FAILED, problem=state.last_problem)
            state.last_bypass = now
        elif self._reusable(state, checkout.top_level):
            return _answer(CapturePhase.DONE, snapshot=state.snapshot, reused=True)
        self._start(state, checkout, workspace)
        return self._subscribe(state, Subscription(index_state, head, joined=False))

    def _reusable(self, state: _Checkout, top_level: Path) -> bool:
        """Whether an asked-for capture answers with the last one: idle, current and recent."""
        now = self._clock()
        snapshot = state.snapshot
        return (
            not state.running()
            and now >= state.retry_after
            and state.finished_at is not None
            and not state.stale
            and now - state.finished_at < REUSE_WITHIN_S
            # A snapshot's commit is only there while its store is the one kept for it.
            and (
                snapshot is None
                or snapshot.commit is None
                or self._stores.current(top_level) is state.store_record
            )
        )

    def _subscribe(self, state: _Checkout, subscription: Subscription) -> CaptureHandle:
        state.subscriptions.append(subscription)
        state.update(subscription, state.phase)

        def release() -> None:
            with contextlib.suppress(ValueError):
                state.subscriptions.remove(subscription)

        return CaptureHandle(subscription, release)

    def _start(self, state: _Checkout, checkout: GitRepository, workspace: Path) -> None:
        """Start a capture of ``checkout``: the one way a capture begins."""
        if self._closed:
            return
        state.started_index = _index_state(checkout.git_directory)
        state.again = False
        state.still_changing = False
        self._begin_run(state)
        state.capturing = asyncio.create_task(self._capture(state, checkout, workspace))

    def _begin_run(self, state: _Checkout) -> None:
        state.capture_id = str(next(self._capture_ids))
        state.run_started_at = self._clock()
        state.run_head = None
        state.phase = CapturePhase.QUEUED

    def published(self, checkout: GitRepository) -> WorkingCopySnapshot | None:
        """The last published snapshot for ``checkout``, without starting a capture."""
        state = self._checkouts.get(checkout.top_level)
        return state.snapshot if state is not None else None

    def capturing(self, checkout: GitRepository) -> bool:
        """Whether a capture for ``checkout`` is running."""
        state = self._checkouts.get(checkout.top_level)
        return state is not None and state.capturing is not None and not state.capturing.done()

    async def store_for(self, checkout: GitRepository) -> GitRepository | None:
        """The store a published snapshot of ``checkout`` lives in, while it passes its check.

        A store changed, or removed to make room for another, serves nothing until the next
        capture makes it again. The check reads the store's files, so it runs in a thread.
        """
        while True:
            state = self._checkouts.get(checkout.top_level)
            if state is None or state.store is None or state.store_record is None:
                return None
            # Identity and files checked together: a store made again at the same path
            # passes the old record's file check without the snapshot's objects.
            record = state.store_record
            usable = await asyncio.to_thread(self._stores.serves, checkout.top_level, record)
            if state.store_record is not record:
                continue  # a capture replaced it during the check: check the new one instead
            if not usable:
                state.stale = True
                state.drop_snapshot()
                return None
            return state.store

    def kept(self, checkout: GitRepository) -> list[str]:
        """The snapshot commits of ``checkout`` its store can still read, newest first."""
        state = self._checkouts.get(checkout.top_level)
        return list(state.kept) if state is not None else []

    def failing(self, checkout: GitRepository) -> bool:
        """Whether the last capture of ``checkout`` failed, e.g. its store was refused."""
        state = self._checkouts.get(checkout.top_level)
        return state is not None and state.failures > 0

    async def cancel_captures(self) -> None:
        """Stop every capture, wait until each has, and tell every caller still waiting.

        No capture starts and no caller is let in afterwards, including a request that was
        still reading HEAD when this began.
        """
        self._closed = True
        running = [
            state.capturing
            for state in self._checkouts.values()
            if state.capturing is not None and not state.capturing.done()
        ]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        # A capture cancelled before its first step never ran its own cleanup.
        for state in self._checkouts.values():
            state.tell(CapturePhase.FAILED, problem=CaptureProblem.UNAVAILABLE)
            state.subscriptions.clear()

    def mark_stale(self, checkout: GitRepository) -> None:
        """Capture ``checkout`` again on the next request."""
        state = self._checkouts.get(checkout.top_level)
        if state is not None:
            state.stale = True

    def mark_objects_missing(self, checkout: GitRepository) -> None:
        """An object the snapshot needs is gone, e.g. after a gc: capture again, in a new store.

        The store's refs may name the lost objects, which would fail every later capture.
        """
        state = self._checkouts.get(checkout.top_level)
        if state is not None:
            state.stale = True
            state.objects_missing = True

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
        try:
            with self._stores.in_use(checkout.top_level):
                await self._capture_in_use(state, checkout, workspace)
        finally:
            # Cancelled, e.g. at shutdown, or failed some other way: nobody waits on.
            state.tell(CapturePhase.FAILED, problem=CaptureProblem.UNAVAILABLE)
            state.subscriptions.clear()

    async def _capture_in_use(
        self, state: _Checkout, checkout: GitRepository, workspace: Path
    ) -> None:
        reruns = 0
        while True:
            deadline = Deadline(CAPTURE_BUDGET_S)

            def progress(phase: CapturePhase) -> None:
                state.phase = phase
                state.tell(phase)

            def on_head(head: str) -> None:
                state.run_head = head

            try:
                if state.objects_missing:
                    state.objects_missing = False
                    await self._stores.forget(checkout.top_level)
                    state.drop_snapshot()
                store = await self._stores.store_for(checkout, workspace, deadline)
                if store is not state.store_record:
                    state.drop_snapshot()  # made again: the old snapshot's objects are gone
                    state.store_record = store
                repository = await GitRepository.for_store(
                    checkout, store.path, store.index, deadline
                )
                snapshot = await capture(
                    checkout,
                    repository,
                    deadline,
                    state.snapshot,
                    progress=progress,
                    on_head=on_head,
                )
                if snapshot is not None:
                    kept = state.kept
                    if state.store_record is store:
                        kept = await publish(
                            repository, snapshot, state.snapshot, deadline, state.kept
                        )
                    # Checked again after publish's await, with nothing awaited before the
                    # assignments: a read that found this store changed while it captured or
                    # published leaves none of it offered, and the next read captures again.
                    if state.store_record is not store:
                        state.stale = True
                    else:
                        state.kept = kept
                        state.snapshot = snapshot
                        state.store = repository
                        state.stale = False
                # Finished, with or without a first commit to capture: no failure in a row,
                # and no wait left from one; a stop at the rerun cap sets its own below.
                state.failures = 0
                state.timeouts = 0
                state.retry_after = 0.0
                state.finished_at = self._clock()
                self._finish(state, follow=state.again and reruns < MAX_RERUNS)
            except HeadMoved:
                state.again = True  # nothing published: everyone waiting follows the rerun
            except (GitError, StoreUnavailable, OSError) as exc:
                state.failures += 1
                _logger.info("Working-copy capture failed: %s", type(exc).__name__)
                if isinstance(exc, GitError) and snapshot_store.is_missing_object_error(exc):
                    await self._stores.forget(checkout.top_level)
                    state.drop_snapshot()
                timed_out = isinstance(exc, GitError) and exc.problem is GitProblem.TIMEOUT
                state.timeouts = state.timeouts + 1 if timed_out else 0
                # The last snapshot stays; the next capture waits, longer after each timeout.
                state.retry_after = self._clock() + _retry_wait(state.timeouts)
                state.last_problem = _problem(exc)
                state.tell(
                    CapturePhase.FAILED,
                    problem=state.last_problem,
                    retry_at=state.retry_after if timed_out else None,
                )
                return
            if not state.again:
                return
            if reruns == MAX_RERUNS:
                # Still changing: leave it to a later request, not a slot held for as long.
                # It ran to the end without timing out, so the timeouts in a row end too.
                state.again = False
                state.timeouts = 0
                state.still_changing = True
                state.retry_after = self._clock() + REFRESH_AFTER_S
                state.tell(CapturePhase.DONE, snapshot=state.snapshot, reused=True)
                return
            reruns += 1
            state.again = False
            state.started_index = _index_state(checkout.git_directory)
            self._begin_run(state)
            for subscription in state.subscriptions:
                subscription.needs_follow_up = False  # this one starts after they asked
                state.update(subscription, state.phase)

    def _finish(self, state: _Checkout, *, follow: bool) -> None:
        """Answer each caller this capture satisfies; the rest follow the one after it.

        A follow-up starts after its callers asked, so it satisfies them: none follows two.
        Without one, e.g. past the rerun cap, they get the latest snapshot, marked reused.
        """
        waiting = []
        for subscription in state.subscriptions:
            if follow and subscription.needs_follow_up:
                waiting.append(subscription)
                continue
            state.update(
                subscription,
                CapturePhase.DONE,
                snapshot=state.snapshot,
                reused=subscription.needs_follow_up,
            )
        state.subscriptions[:] = waiting


def _answer(phase: CapturePhase, **details: object) -> CaptureHandle:
    """A handle answered at once, without following a capture."""
    return CaptureHandle(None, immediate=CaptureUpdate("", phase, **details))  # ty: ignore[invalid-argument-type]


def _problem(error: Exception) -> CaptureProblem:
    if isinstance(error, StoresBusy):
        return CaptureProblem.BUSY
    if isinstance(error, StoreUnavailable):
        return CaptureProblem.UNAVAILABLE
    if isinstance(error, GitError) and error.problem is GitProblem.TIMEOUT:
        return CaptureProblem.TIMED_OUT
    return CaptureProblem.GIT_FAILED


async def _head(checkout: GitRepository) -> str | None:
    """HEAD's commit, or ``None`` when there's no first commit or it can't be read in time."""
    try:
        found = await checkout.run_unchecked(
            ["rev-parse", "--verify", "-q", "--end-of-options", "HEAD^{commit}"],
            deadline=Deadline(_HEAD_BUDGET_S),
        )
    except GitError:
        return None
    return found.stdout.decode().strip() if found.success else None


_HEAD_BUDGET_S = 10.0
