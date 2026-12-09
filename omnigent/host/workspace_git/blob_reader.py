"""Reads a checkout's blobs through one long-lived ``git cat-file --batch-command``.

A base-file read otherwise starts three Git processes after discovery: ``ls-tree`` to check
the path's entry, ``cat-file --batch-check`` for the size and ``cat-file blob`` for the
content. Here one process per repository answers both with two short requests.

Only an exact answer is used. Each reply is checked against what was asked, and anything
else, including a well-formed answer naming another object, kills the process and leaves the
read to the caller's spawning path, which classifies refusals as it always has. A process
that keeps failing sends its repository to that path for a while.

At most :data:`PER_REPOSITORY` processes serve one repository and :data:`PER_HOST` the host.
A process is closed after :data:`IDLE_S` idle and retired after :data:`LIFETIME_S` or
:data:`LIFETIME_READS`. Nothing runs, and Git's version isn't read, before the first read.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import os
import re
import time
import weakref
from collections.abc import Callable
from pathlib import Path

from omnigent.host.workspace_git import runner
from omnigent.host.workspace_git.runner import (
    Deadline,
    GitError,
    GitProblem,
    GitRepository,
    OwnedProcess,
)

PER_REPOSITORY = 2
PER_HOST = 8
IDLE_S = 30.0
LIFETIME_S = 600.0
LIFETIME_READS = 10_000
# Crashes in a row that send a repository to the spawning path, and for how long.
GUARD_CRASHES = 3
GUARD_WINDOW_S = 60.0
GUARD_FALLBACK_S = 300.0
GUARD_ENTRIES = 64
# `cat-file --batch-command` arrived in this release.
BATCH_COMMAND_VERSION = (2, 36)
# Bounds a process's own caches; the mapped pack index is shared page cache.
_CONFIGURATION = ("core.deltaBaseCacheLimit=16m", "core.packedGitLimit=256m")
# `<object> <type> <size>`, as `info` and `contents` answer for an object that exists.
_HEADER = re.compile(rb"([0-9a-f]{40}|[0-9a-f]{64}) ([a-z]+) (0|[1-9][0-9]{0,15})\n")

# Tests replace these: the clock the timers and the guard read, and how a process starts.
clock: Callable[[], float] = time.monotonic


@dataclasses.dataclass(frozen=True)
class BlobRead:
    """A blob the batch process read: its size, and its content unless it's over the limit."""

    size: int
    content: bytes | None


class _Broken(Exception):
    """The process answered something other than what was asked; it's killed."""

    def __init__(self, *, crashed: bool, replied: bool) -> None:
        super().__init__()
        self.crashed = crashed  # EOF or a malformed reply, rather than a mismatched answer
        self.replied = replied  # some reply arrived before it broke


@dataclasses.dataclass(frozen=True)
class _Key:
    """A repository's identity: its directories, and its objects directory on disk."""

    git_directory: Path
    common_directory: Path
    objects_device: int
    objects_inode: int

    @property
    def place(self) -> tuple[Path, Path]:
        return self.git_directory, self.common_directory


class _BatchProcess:
    """One running ``cat-file --batch-command``, answering one read at a time."""

    def __init__(self, registry: _Registry, key: _Key, process: OwnedProcess) -> None:
        self.key = key
        self.process = process
        self.lock = asyncio.Lock()
        self.started_at = clock()
        self.used_at = self.started_at
        self.reads = 0
        self.closed = False
        self._registry = registry
        self._idle: asyncio.TimerHandle | None = None
        assert process.stderr is not None
        # Drained and capped, so a chatty Git can't fill the pipe and stall.
        self._stderr = asyncio.ensure_future(runner._drain(process.stderr))
        self._arm_idle()

    @property
    def expired(self) -> bool:
        return self.reads >= LIFETIME_READS or clock() - self.started_at >= LIFETIME_S

    def _arm_idle(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
        self._idle = asyncio.get_running_loop().call_later(IDLE_S, self._close_if_idle)

    def _close_if_idle(self) -> None:
        self._idle = None
        if not self.lock.locked() and not self.closed:
            self._registry.discard(self)

    async def read(
        self, commit: str, top_path: str, object_name: str, limit: int, deadline: Deadline
    ) -> BlobRead:
        """Read ``object_name`` when it's the blob at ``commit:top_path``.

        :raises _Broken: For any answer but that blob's, or a reply the protocol doesn't allow.
        :raises GitError: TIMEOUT when the deadline ends first.
        """
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None
        replied = False
        try:
            async with asyncio.timeout(deadline.remaining()):
                stdin.write(f"info {commit}:{top_path}\nflush\n".encode())
                await stdin.drain()
                info = await stdout.readline()
                replied = bool(info)
                size = _matching_size(info, object_name)
                if size > limit:
                    return BlobRead(size, None)
                stdin.write(f"contents {object_name}\nflush\n".encode())
                await stdin.drain()
                # The same header again, then exactly that many bytes and a newline.
                if await stdout.readline() != info:
                    raise _Broken(crashed=True, replied=True)
                content = await stdout.readexactly(size)
                if await stdout.readexactly(1) != b"\n":
                    raise _Broken(crashed=True, replied=True)
                return BlobRead(size, content)
        except TimeoutError:
            raise GitError(GitProblem.TIMEOUT) from None
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, OSError):
            # EOF, an overlong line or a closed pipe: the process is gone or lost its place.
            raise _Broken(crashed=True, replied=replied) from None
        finally:
            self.reads += 1
            self.used_at = clock()
            if not self.closed:
                self._arm_idle()

    async def close(self) -> None:
        self.closed = True
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self._stderr.cancel()
        await self.process.close()


def _matching_size(info: bytes, object_name: str) -> int:
    """The size ``info`` gives ``object_name`` as a blob; anything else is :class:`_Broken`."""
    header = _HEADER.fullmatch(info)
    if header is None:
        # `<name> missing`, `<name> ambiguous` and the like end in a newline; a reply that
        # doesn't is the process failing, not an answer.
        raise _Broken(crashed=not info.endswith(b"\n") or b" " not in info, replied=bool(info))
    name, kind, size = header.groups()
    if name.decode() != object_name or kind != b"blob":
        raise _Broken(crashed=False, replied=True)
    return int(size)


@dataclasses.dataclass
class _Guard:
    crashes: collections.deque[float] = dataclasses.field(default_factory=collections.deque)
    fallback_until: float = 0.0


class _Registry:
    """This event loop's batch processes and crash guards."""

    def __init__(self) -> None:
        self.processes: dict[tuple[Path, Path], list[_BatchProcess]] = {}
        self.guards: collections.OrderedDict[tuple[Path, Path], _Guard] = collections.OrderedDict()
        # Processes being started, by repository: counted against the caps before they run.
        self.starting: collections.Counter[tuple[Path, Path]] = collections.Counter()
        # Reads waiting for a process to come free, woken whenever one does or closes.
        self.waiters: set[asyncio.Future[None]] = set()
        self._closing: set[asyncio.Task[None]] = set()

    def all(self) -> list[_BatchProcess]:
        return [process for group in self.processes.values() for process in group]

    def count(self) -> int:
        """Processes running or starting, against :data:`PER_HOST`."""
        return len(self.all()) + sum(self.starting.values())

    def discard(self, process: _BatchProcess) -> None:
        """Take ``process`` out and close it in the background."""
        group = self.processes.get(process.key.place, [])
        if process in group:
            group.remove(process)
            if not group:
                del self.processes[process.key.place]
        if process.closed:
            return
        process.closed = True
        closing = asyncio.ensure_future(process.close())
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)
        closing.add_done_callback(lambda _done: self.wake())

    def wake(self) -> None:
        for waiter in self.waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def close_all(self) -> None:
        for process in self.all():
            self.discard(process)
        await asyncio.gather(*self._closing, return_exceptions=True)

    def guard(self, place: tuple[Path, Path]) -> _Guard | None:
        guard = self.guards.get(place)
        if guard is None:
            return None
        now = clock()
        if guard.fallback_until <= now and (
            not guard.crashes or now - guard.crashes[-1] >= GUARD_FALLBACK_S
        ):
            del self.guards[place]  # nothing in five minutes
            return None
        return guard

    def falls_back(self, place: tuple[Path, Path]) -> bool:
        guard = self.guard(place)
        return guard is not None and guard.fallback_until > clock()

    def record_crash(self, place: tuple[Path, Path]) -> None:
        now = clock()
        guard = self.guard(place) or _Guard()
        self.guards[place] = guard
        self.guards.move_to_end(place)
        while len(self.guards) > GUARD_ENTRIES:
            self.guards.popitem(last=False)
        guard.crashes.append(now)
        while guard.crashes and now - guard.crashes[0] > GUARD_WINDOW_S:
            guard.crashes.popleft()
        if len(guard.crashes) >= GUARD_CRASHES:
            guard.fallback_until = now + GUARD_FALLBACK_S
            guard.crashes.clear()
            for process in list(self.processes.get(place, [])):
                self.discard(process)


_registries: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Registry] = (
    weakref.WeakKeyDictionary()
)
# Whether this host's Git has `--batch-command`; read once, at the first read.
_batch_command: bool | None = None


def _registry() -> _Registry:
    loop = asyncio.get_running_loop()
    registry = _registries.get(loop)
    if registry is None:
        registry = _registries[loop] = _Registry()
    return registry


async def _supported(deadline: Deadline) -> bool:
    global _batch_command
    if _batch_command is None:
        version = await runner.git_version(deadline)
        _batch_command = version is not None and version >= BATCH_COMMAND_VERSION
    return _batch_command


def _key(repository: GitRepository) -> _Key | None:
    try:
        objects = os.stat(repository.common_directory / "objects")
    except OSError:
        return None
    return _Key(
        repository.git_directory,
        repository.common_directory,
        objects.st_dev,
        objects.st_ino,
    )


def _argv(repository: GitRepository) -> list[str]:
    """The batch process's command line, built as for every Git child of a checkout."""
    return runner.git_argv(
        [*repository.repository_arguments(), "cat-file", "--batch-command", "--buffer"],
        _CONFIGURATION,
    )


async def _start(repository: GitRepository, key: _Key, deadline: Deadline) -> _BatchProcess:
    """Start a process, holding a spawn slot only while it starts."""
    registry = _registry()
    argv = _argv(repository)
    async with contextlib.AsyncExitStack() as held:
        try:
            async with asyncio.timeout(deadline.remaining()):
                for semaphore in (repository.slots, runner.host_semaphore()):
                    await semaphore.acquire()
                    held.callback(semaphore.release)
        except TimeoutError:
            raise GitError(GitProblem.TIMEOUT) from None
        try:
            process = await runner.start_owned_process(
                argv,
                cwd=repository.working_directory,
                env=runner.git_environment(),
                interactive_stdin=True,
            )
        except OSError:
            raise GitError(GitProblem.UNAVAILABLE) from None
    started = _BatchProcess(registry, key, process)
    registry.processes.setdefault(key.place, []).append(started)
    return started


async def _acquire(repository: GitRepository, key: _Key, deadline: Deadline) -> _BatchProcess:
    """An idle process for ``key``, started if there's room; waits within ``deadline``."""
    registry = _registry()
    try:
        async with asyncio.timeout(deadline.remaining()):
            while True:
                group = registry.processes.get(key.place, [])
                for process in list(group):
                    if process.key != key or process.expired:
                        # Made again at its path, or past its lifetime: a new one takes over.
                        if not process.lock.locked():
                            registry.discard(process)
                for process in registry.processes.get(key.place, []):
                    if not process.lock.locked() and not process.closed:
                        await process.lock.acquire()
                        return process
                here = len(registry.processes.get(key.place, [])) + registry.starting[key.place]
                if here < PER_REPOSITORY:
                    if registry.count() >= PER_HOST:
                        running = registry.all()
                        idle = [process for process in running if not process.lock.locked()]
                        if idle:
                            registry.discard(min(idle, key=lambda process: process.used_at))
                    if registry.count() < PER_HOST:
                        # Counted from here, so reads arriving while it starts wait for it.
                        registry.starting[key.place] += 1
                        try:
                            process = await _start(repository, key, deadline)
                        finally:
                            registry.starting[key.place] -= 1
                            if not registry.starting[key.place]:
                                del registry.starting[key.place]
                            registry.wake()
                        await process.lock.acquire()
                        return process
                waiter = asyncio.get_running_loop().create_future()
                registry.waiters.add(waiter)
                try:
                    await waiter
                finally:
                    registry.waiters.discard(waiter)
    except TimeoutError:
        raise GitError(GitProblem.TIMEOUT) from None


def _release(process: _BatchProcess) -> None:
    process.lock.release()
    registry = _registry()
    if process.expired:
        registry.discard(process)
    registry.wake()


async def read_blob(
    repository: GitRepository,
    commit: str,
    top_path: str,
    object_name: str,
    limit: int,
    deadline: Deadline,
) -> BlobRead | None:
    """Read ``object_name`` through the repository's batch process, if it's the path's blob.

    :param commit: A full object name, already checked.
    :param top_path: The path from the repository's top level, already validated.
    :param object_name: A full object name, already checked.
    :param limit: The most bytes to read; a larger blob answers with its size alone.
    :returns: The blob, or ``None`` for the caller's own path: a path the protocol can't
        carry, a snapshot store, an older Git, a repository that kept failing, or any answer
        other than that blob.
    :raises GitError: TIMEOUT when the deadline ends first, as the spawning path would.
    """
    # The caller's limit is the read limit already; this bounds it before any read regardless.
    from omnigent.host.workspace_git.working_copy import DEFAULT_MAXIMUM_READ_BYTES

    limit = min(limit, DEFAULT_MAXIMUM_READ_BYTES)
    if "\n" in top_path or "\r" in top_path or repository.store_environment:
        return None
    if not await _supported(deadline):
        return None
    key = _key(repository)
    registry = _registry()
    if key is None or registry.falls_back(key.place):
        return None
    for attempt in range(2):
        process = await _acquire(repository, key, deadline)
        try:
            return await process.read(commit, top_path, object_name, limit, deadline)
        except _Broken as broken:
            registry.discard(process)
            if not broken.crashed:
                return None  # a well-formed answer naming something else: the caller classifies
            registry.record_crash(key.place)
            if broken.replied or attempt or registry.falls_back(key.place):
                return None
        except BaseException:
            # A timeout or cancellation leaves the stream mid-reply: the process can't be reused.
            registry.discard(process)
            raise
        finally:
            if not process.closed:
                _release(process)
    return None


async def close_all() -> None:
    """Close every batch process this event loop runs, e.g. at shutdown."""
    registry = _registries.get(asyncio.get_running_loop())
    if registry is not None:
        await registry.close_all()
