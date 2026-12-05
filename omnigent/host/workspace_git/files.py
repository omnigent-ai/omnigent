"""A workspace's file list from Git, through the hardened runner only.

The workspace API's file search reads its candidates here instead of from the
REST routes' change registry, whose Git calls run outside the runner and may
write the repository's configuration. This never writes the index or config.
"""

from __future__ import annotations

import asyncio
import itertools
import operator
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from omnigent.host.workspace_git.runner import (
    LISTING_OUTPUT_BYTES,
    Deadline,
    GitError,
    GitRepository,
    failure,
)

# How long an untracked listing is reused at least; `retry_untracked` skips it.
_UNTRACKED_TTL_S = 5.0
# A slow listing is reused this many times as long as it took, so its walks don't run back to back.
_UNTRACKED_REUSE_FACTOR = 2
# How long a search waits for untracked files before answering without them; a
# huge checkout's walk takes over a minute, and finishes in the background meanwhile.
_UNTRACKED_WAIT_S = 2.0
# The background walk's own limit.
_UNTRACKED_LISTING_S = 180.0
_MAX_CACHED_WORKSPACES = 64
# The tracked list's own cap: a repository with 1.6 million files lists 136 MB.
TRACKED_LISTING_BYTES = 512 * 1024 * 1024
# Tracked paths kept across workspaces; older workspaces' lists go first.
_MAX_CACHED_TRACKED_PATHS = 4_000_000
# Records that could name a path outside the workspace, framed by NULs.
_UNSAFE_RECORD_PARTS = (b"\0/", b"//", b"/./", b"/../", b"\0./", b"\0../", b"/.\0", b"/..\0")
_UNSAFE_RECORDS = (b"\0.\0", b"\0..\0", b"\0\0", b"/\0")


@dataclass(frozen=True)
class FileListing:
    """The files Git knows beneath a workspace, relative to it.

    :param tracked: Paths in the index, in path order. Shared with later
        listings while the paths are unchanged, so it must not be modified.
    :param untracked: Untracked, unignored files; a nested repository is
        its directory. ``None`` when they couldn't be listed.
    :param incomplete: A listing stopped at its size cap.
    """

    tracked: list[str]
    untracked: list[str] | None
    incomplete: bool


def is_inside(path: str) -> bool:
    """Whether a path Git listed stays beneath the directory it was listed from.

    A crafted index could name ``../x`` or an absolute path.
    """
    return (
        bool(path)
        and not path.startswith("/")
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def _paths(output: bytes) -> list[str]:
    """The paths in ``git ls-files -z`` output that stay inside the workspace, once each."""
    # Decoded at once when no record could leave the workspace; else record by record.
    framed = b"\0" + output
    if not any(part in framed for part in (*_UNSAFE_RECORD_PARTS, *_UNSAFE_RECORDS)):
        try:
            records = output.decode().split("\0")
        except UnicodeDecodeError:
            pass
        else:
            records.pop()  # empty, or cut off at the cap
            return list(dict.fromkeys(records))
    return _checked_paths(output)


def _checked_paths(output: bytes) -> list[str]:
    records = output.split(b"\0")
    # The last record is empty after a complete listing, or cut off after a partial one.
    records.pop()
    paths: dict[str, None] = {}
    for record in records:
        try:
            path = record.decode()
        except UnicodeDecodeError:
            continue  # no response can carry a name that isn't UTF-8
        path = path.rstrip("/")  # a nested repository ends in "/"
        if not is_inside(path):
            continue
        # Unmerged files repeat once per stage.
        paths[path] = None
    return list(paths)


class _TrackedListReader:
    """Parses ``git ls-files -z`` output as it arrives, reusing ``kept`` while it matches.

    Git lists in path order, so an unmerged file's repeated records are adjacent.
    """

    def __init__(self, kept: list[str] | None) -> None:
        self._kept = kept if kept is not None else []
        self._matched = 0  # leading paths of ``kept`` listed again so far
        # The paths listed, once they differ from ``kept``.
        self._built: list[str] | None = None if kept is not None else []
        self._rest = bytearray()  # a record not yet ended by its NUL

    def feed(self, chunk: bytes) -> None:
        # Only the new chunk is searched, and a long record is copied once as it grows.
        end = chunk.rfind(b"\0") + 1
        if not end:
            self._rest += chunk
            return
        records = bytes(self._rest) + chunk[:end] if self._rest else chunk[:end]
        self._rest = bytearray(chunk[end:])
        self._add(_paths(records))

    def _add(self, paths: list[str]) -> None:
        if self._built is not None:
            self._built.extend(paths)
            return
        kept, matched = self._kept, self._matched
        for index, path in enumerate(paths):
            if matched < len(kept) and kept[matched] == path:
                matched += 1
            elif not (matched and kept[matched - 1] == path):
                self._built = [*kept[:matched], *paths[index:]]
                return
        self._matched = matched

    def finish(self) -> list[str]:
        """The paths in path order, once each: ``kept`` itself when they're the same.

        A record cut off at the cap is left out.
        """
        if self._built is None:
            if self._matched == len(self._kept):
                return self._kept
            self._built = self._kept[: self._matched]
        paths = self._built
        if not all(map(operator.le, paths, itertools.islice(paths, 1, None))):
            paths.sort()  # Git lists in byte order, which is path order for UTF-8
        if any(map(operator.eq, paths, itertools.islice(paths, 1, None))):
            paths = list(dict.fromkeys(paths))
        return paths


class WorkspaceFiles:
    """Lists one workspace's files through the runner.

    :param root: The workspace directory, resolved.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        # The index state, its paths, and whether the listing hit the cap.
        self._tracked: tuple[tuple[int, ...], list[str], bool] | None = None
        self._untracked: _UntrackedListing | None = None
        # The walk in progress, shared by searches and finished even when they stop waiting.
        self._untracked_refresh: asyncio.Task[None] | None = None
        self._untracked_refresh_started = 0.0

    async def list_files(
        self, deadline: Deadline, *, retry_untracked: bool = False
    ) -> FileListing | None:
        """List the workspace's files, or ``None`` outside a Git repository.

        :param deadline: The RPC's deadline, shared by every command.
        :param retry_untracked: List untracked files again even if a recent list exists.
        :raises GitError: When the repository or its tracked files can't be read.
        """
        repository = await GitRepository.discover(self._root, deadline)
        if repository is None:
            return None
        tracked, tracked_incomplete = await self._list_tracked(repository, deadline)
        untracked, untracked_incomplete = await self._list_untracked(
            repository, deadline, retry=retry_untracked
        )
        return FileListing(
            tracked=tracked,
            untracked=untracked,
            incomplete=tracked_incomplete or untracked_incomplete,
        )

    async def _list_tracked(
        self, repository: GitRepository, deadline: Deadline
    ) -> tuple[list[str], bool]:
        # The index alone decides the listing, so an unchanged index reuses it.
        index = _index_state(repository.git_directory)
        cached = self._tracked
        if index is not None and cached is not None and cached[0] == index:
            return cached[1], cached[2]
        # Parsed as it arrives, so the output is never held whole. Git rewrites the
        # index often without changing its paths, e.g. for `git status`: then the
        # kept list is returned, and nothing new is held.
        reader = _TrackedListReader(cached[1] if cached is not None else None)
        output = await repository.run_unchecked(
            ["ls-files", "--cached", "-z", "--", "."],
            deadline=deadline,
            stdout_bytes=TRACKED_LISTING_BYTES,
            allow_partial=True,
            stdout_sink=reader.feed,
        )
        if not output.success and not output.overflowed:
            raise failure(output, "ls-files")
        paths = reader.finish()
        if index is not None:
            self._tracked = (index, paths, output.overflowed)
            _keep_tracked_budget(self)
        return paths, output.overflowed

    def tracked_paths_held(self) -> int:
        """How many tracked paths this lister keeps for reuse."""
        return len(self._tracked[1]) if self._tracked is not None else 0

    def forget_tracked(self) -> None:
        """Drop the kept tracked list; the next listing reads it again."""
        self._tracked = None

    async def _list_untracked(
        self, repository: GitRepository, deadline: Deadline, *, retry: bool
    ) -> tuple[list[str] | None, bool]:
        """The untracked files, from a walk that runs on without holding up the search.

        :returns: The newest list, ``None`` while none could be listed, and whether it hit its cap.
        """
        last = self._untracked
        if last is not None and not retry and time.monotonic() < last.reuse_until:
            return last.paths, last.incomplete
        refresh = self._untracked_refresh
        if (
            refresh is None
            or refresh.done()
            or refresh.get_loop() is not asyncio.get_running_loop()
        ):
            refresh = asyncio.create_task(self._refresh_untracked(repository))
            self._untracked_refresh = refresh
            self._untracked_refresh_started = time.monotonic()
        if retry:
            wait = deadline.remaining()
        elif last is None or last.took < _UNTRACKED_WAIT_S:
            # Searches typed while a walk runs wait only until it's been running the wait.
            waited = time.monotonic() - self._untracked_refresh_started
            wait = min(deadline.remaining(), max(0.0, _UNTRACKED_WAIT_S - waited))
        else:
            wait = 0.0  # a walk known to be slow: the last list answers meanwhile
        if wait:
            await asyncio.wait({refresh}, timeout=wait)
        latest = self._untracked
        return (latest.paths, latest.incomplete) if latest is not None else (None, False)

    async def _refresh_untracked(self, repository: GitRepository) -> None:
        """List untracked files; a failure keeps the last list until the next walk is due."""
        started = time.monotonic()
        paths: list[str] | None = None
        overflowed = False
        try:
            output = await repository.run_unchecked(
                ["ls-files", "--others", "--exclude-standard", "-z", "--", "."],
                deadline=Deadline(_UNTRACKED_LISTING_S),
                stdout_bytes=LISTING_OUTPUT_BYTES,
                allow_partial=True,
                # A walk can run for minutes; the searches' own Git calls mustn't wait behind it.
                background=True,
            )
        except GitError:
            output = None
        if output is not None and (output.success or output.overflowed):
            paths, overflowed = _paths(output.stdout), output.overflowed
        elif self._untracked is not None:
            paths, overflowed = self._untracked.paths, self._untracked.incomplete
        finished = time.monotonic()
        took = finished - started
        self._untracked = _UntrackedListing(
            paths=paths,
            incomplete=overflowed,
            took=took,
            reuse_until=finished + max(_UNTRACKED_TTL_S, _UNTRACKED_REUSE_FACTOR * took),
        )


@dataclass(frozen=True)
class _UntrackedListing:
    """Untracked files as last listed.

    :param paths: ``None`` when no walk has listed them yet.
    :param took: Seconds the last walk ran.
    :param reuse_until: Monotonic time until which searches reuse it without walking again.
    """

    paths: list[str] | None
    incomplete: bool
    took: float
    reuse_until: float


def _index_state(git_directory: Path) -> tuple[int, ...] | None:
    """What changes whenever Git writes the index, or ``None`` without one."""
    try:
        found = os.stat(git_directory / "index")
    except OSError:
        return None
    return (found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


_by_root: OrderedDict[Path, WorkspaceFiles] = OrderedDict()


def workspace_files(root: Path) -> WorkspaceFiles:
    """The shared lister for ``root``, so its listings are reused across calls."""
    files = _by_root.pop(root, None) or WorkspaceFiles(root)
    _by_root[root] = files
    while len(_by_root) > _MAX_CACHED_WORKSPACES:
        _by_root.popitem(last=False)
    return files


def _keep_tracked_budget(loaded: WorkspaceFiles) -> None:
    """Past the budget, drop the least recently used workspaces' tracked lists but ``loaded``'s."""
    others = [lister for lister in _by_root.values() if lister is not loaded]
    held = loaded.tracked_paths_held() + sum(lister.tracked_paths_held() for lister in others)
    for lister in others:
        if held <= _MAX_CACHED_TRACKED_PATHS:
            break
        held -= lister.tracked_paths_held()
        lister.forget_tracked()
