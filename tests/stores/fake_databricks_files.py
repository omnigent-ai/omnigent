"""In-memory stand-in for the Databricks Files API and advisory locks.

Reproduces the measured behavior of ``WorkspaceClient.files`` against a UC
volume, including its rough edges, so the volume space store can be tested
without a workspace:

- ``upload`` creates missing parent directories, and a create-only upload
  (``overwrite=False``) is atomic: exactly one of several concurrent writers
  wins; the losers raise ``AlreadyExists``, or ``TypeError`` when the fake is
  asked to model the SDK versions whose request logger fails instead.
- ``list_directory_contents`` returns files before directories, each group in
  insertion order — not name order.
- ``delete_directory`` on a non-empty directory raises ``BadRequest``, and
  on a file raises ``NotFound``; ``create_directory`` on a file raises
  ``ResourceConflict``;
  metadata lookups of a missing path raise ``NotFound`` whose ``error_code``
  is ``None``, and ``get_metadata`` of a directory path raises ``NotFound``.

:class:`InProcessLocks` is the lock-coordinator double: shared and exclusive
per-key gates with a wait timeout, matching the store's Postgres advisory
locks' yield-``False`` timeout semantics for one process.
"""

from __future__ import annotations

import io
import os
import posixpath
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from omnigent.stores.space_store import SpaceStore, _user_key

# How many entries one fake page serves, matching the Files API's own page.
_FAKE_PAGE_SIZE = 1000


def _normalized(path: str) -> str:
    """The transport's own path view: `.` and `..` components and empty ones
    are resolved away before the request is served, as the HTTP layer does."""
    return posixpath.normpath(path)


def _sdk_errors():
    """The SDK's exception classes, imported only when a volume case runs.

    Local-only collection works without the Databricks extra this way."""
    from databricks.sdk.errors import platform

    return platform


if TYPE_CHECKING:
    from sqlalchemy import Engine

    from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore


class _Entry:
    """One node of the fake tree."""

    __slots__ = ("content", "is_directory", "last_modified_ms")

    def __init__(
        self, *, is_directory: bool, content: bytes = b"", last_modified_ms: int = 0
    ) -> None:
        self.is_directory = is_directory
        self.content = content
        self.last_modified_ms = last_modified_ms


class _DownloadResponse:
    """The shape of the SDK's download result the store reads."""

    def __init__(self, content: bytes) -> None:
        self.contents = io.BytesIO(content)


class _ArrivalEvent(threading.Event):
    """An event that sets only once this many arrivals have been counted."""

    def __init__(self, count: int) -> None:
        super().__init__()
        self._arrivals = count

    def set(self) -> None:
        self._arrivals -= 1
        if self._arrivals <= 0:
            super().set()


class _DirectoryEntry:
    """The shape of a listed entry the store reads."""

    def __init__(
        self, name: str, path: str, is_directory: bool, size: int, last_modified: int
    ) -> None:
        self.name = name
        self.path = path
        self.is_directory = is_directory
        self.file_size = size
        self.last_modified = last_modified


class FakeDatabricksFiles:
    """The ``files`` API surface over one in-memory tree, safe across threads.

    Paths are absolute POSIX paths under the volume root the store was built
    with. ``calls`` records every operation's name, for asserting a code path
    did no I/O.
    """

    def __init__(self, *, upload_conflict_raises: type[Exception] | None = None) -> None:
        """
        :param upload_conflict_raises: Raised instead of ``AlreadyExists`` when a
            create-only upload collides, modeling the SDK versions whose
            round-trip logger fails on the losing request.
        """
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.RLock()
        self._calls: list[str] = []
        self._upload_conflict_raises = upload_conflict_raises
        # Fault counters a test sets and reads back: each failed attempt is
        # still recorded in ``calls``, like the real SDK making the call.
        self.directory_delete_failures = 0
        self.unreported_uploads = 0
        # What an unreported upload raises after storing the file: the SDK's
        # logger failure by default, or a lost response's timeout or its
        # retry's AlreadyExists.
        self.unreported_error: Exception = TypeError("the request logger failed")
        self.lost_uploads = 0
        # Path suffixes whose next metadata probe misses once, as a race does.
        self.missed_probes: list[str] = []
        # How many listing entries callers have consumed, so a test can assert
        # a bounded step never drains an unbounded iterator.
        self._listed_entries = 0
        # Gates a test sets to stall calls on a path: (substring, arrived, resume).
        self._gates: list[tuple[str, threading.Event, threading.Event]] = []

    @property
    def calls(self) -> list[str]:
        return list(self._calls)

    @property
    def listed_entries(self) -> int:
        """How many listing entries callers have consumed so far."""
        return self._listed_entries

    def reset_calls(self) -> None:
        """Forget the call log and the listing counter; the tree stays."""
        self._calls.clear()
        self._listed_entries = 0

    def gate_calls(
        self, path_substring: str, *, count: int = 1
    ) -> tuple[threading.Event, threading.Event]:
        """Stall every call whose path contains *path_substring*.

        The returned events let a test hold calls mid-operation: *arrived*
        sets once *count* matching calls are waiting on *resume*, proving
        they are in flight together, and each proceeds once *resume* is set.
        """
        arrived: threading.Event = _ArrivalEvent(count)
        resume = threading.Event()
        self._gates.append((path_substring, arrived, resume))
        return arrived, resume

    def _gated(self, path: str) -> None:
        for substring, arrived, resume in self._gates:
            if substring in path:
                arrived.set()
                if not resume.wait(10):
                    raise TimeoutError(f"a test gate held {path} for over 10 s")

    # ── test-side inspection and fault injection ─────────────

    def tree(self) -> dict[str, _Entry]:
        """The whole tree, for snapshots and layout assertions."""
        with self._lock:
            return dict(self._entries)

    def write_raw(self, path: str, data: bytes, *, last_modified_ms: int | None = None) -> None:
        """Place a file of exactly these bytes, as a test's corruption or stale data."""
        with self._lock:
            self._entries[path] = _Entry(
                is_directory=False,
                content=data,
                last_modified_ms=last_modified_ms
                if last_modified_ms is not None
                else int(time.time() * 1000),
            )

    # ── internals ────────────────────────────────────────────

    def _create_parents(self, path: str) -> None:
        parts = path.strip("/").split("/")
        walked = ""
        for part in parts[:-1]:
            walked = f"{walked}/{part}"
            self._entries.setdefault(walked, _Entry(is_directory=True))

    def _get(self, path: str) -> _Entry | None:
        return self._entries.get(path)

    # ── the files API surface ────────────────────────────────

    def upload(self, file_path: str, contents: object, *, overwrite: bool = False) -> None:
        file_path = _normalized(file_path)
        self._gated(file_path)
        self._calls.append(f"upload:{file_path}")
        data = contents.read() if hasattr(contents, "read") else contents
        assert isinstance(data, bytes)
        with self._lock:
            if self.lost_uploads > 0:
                # Nothing stored; the SDK's request logger then failed.
                self.lost_uploads -= 1
                raise TypeError("the request logger failed")
            found = self._get(file_path)
            if found is not None and found.is_directory:
                raise _sdk_errors().ResourceConflict(f"a directory is at {file_path}")
            if found is not None and not overwrite:
                if self._upload_conflict_raises is not None:
                    raise self._upload_conflict_raises("the request logger failed")
                raise _sdk_errors().AlreadyExists(f"{file_path} already exists")
            self._create_parents(file_path)
            self._entries[file_path] = _Entry(
                is_directory=False, content=data, last_modified_ms=int(time.time() * 1000)
            )
            if self.unreported_uploads > 0:
                # The file persisted; the SDK then failed the call.
                self.unreported_uploads -= 1
                raise self.unreported_error

    def download(self, file_path: str) -> _DownloadResponse:
        file_path = _normalized(file_path)
        self._gated(file_path)
        self._calls.append(f"download:{file_path}")
        with self._lock:
            found = self._get(file_path)
            if found is None or found.is_directory:
                raise _sdk_errors().NotFound(f"no file at {file_path}")
            return _DownloadResponse(found.content)

    def delete(self, file_path: str) -> None:
        file_path = _normalized(file_path)
        self._gated(file_path)
        self._calls.append(f"delete:{file_path}")
        with self._lock:
            found = self._get(file_path)
            if found is None or found.is_directory:
                raise _sdk_errors().NotFound(f"no file at {file_path}")
            del self._entries[file_path]

    def delete_directory(self, directory_path: str) -> None:
        directory_path = _normalized(directory_path)
        self._gated(directory_path)
        self._calls.append(f"delete_directory:{directory_path}")
        with self._lock:
            if self.directory_delete_failures > 0:
                self.directory_delete_failures -= 1
                raise _sdk_errors().BadRequest(f"{directory_path} is not empty")
            found = self._get(directory_path)
            if found is None or not found.is_directory:
                raise _sdk_errors().NotFound(f"no directory at {directory_path}")
            children = [path for path in self._entries if path.startswith(f"{directory_path}/")]
            if children:
                raise _sdk_errors().BadRequest(f"{directory_path} is not empty")
            del self._entries[directory_path]

    def get_metadata(self, file_path: str) -> None:
        file_path = _normalized(file_path)
        self._gated(file_path)
        self._calls.append(f"get_metadata:{file_path}")
        with self._lock:
            missed = next((end for end in self.missed_probes if file_path.endswith(end)), None)
            if missed is not None:
                self.missed_probes.remove(missed)
                raise _sdk_errors().NotFound(f"no file at {file_path}")
            found = self._get(file_path)
            if found is None or found.is_directory:
                raise _sdk_errors().NotFound(f"no file at {file_path}")

    def get_directory_metadata(self, directory_path: str) -> None:
        directory_path = _normalized(directory_path)
        self._gated(directory_path)
        self._calls.append(f"get_directory_metadata:{directory_path}")
        with self._lock:
            found = self._get(directory_path)
            if found is None or not found.is_directory:
                raise _sdk_errors().NotFound(f"no directory at {directory_path}")

    def create_directory(self, directory_path: str) -> None:
        directory_path = _normalized(directory_path)
        self._gated(directory_path)
        self._calls.append(f"create_directory:{directory_path}")
        with self._lock:
            found = self._get(directory_path)
            if found is not None and not found.is_directory:
                raise _sdk_errors().ResourceConflict(f"a file is at {directory_path}")
            self._create_parents(directory_path)
            self._entries.setdefault(directory_path, _Entry(is_directory=True))

    def list_page(
        self,
        directory_path: str,
        *,
        page_size: int | None = None,
        page_token: str | None = None,
    ) -> tuple[list[tuple[str, bool, int | None]], str | None]:
        """One page of a directory listing: the entries, and the token the
        next page continues from, as the Files API answers it."""
        directory_path = _normalized(directory_path)
        self._gated(directory_path)
        self._calls.append(f"list:{directory_path}")
        with self._lock:
            found = self._get(directory_path)
            if found is None or not found.is_directory:
                raise _sdk_errors().NotFound(f"no directory at {directory_path}")
            prefix = f"{directory_path}/"
            children = [
                (path, entry)
                for path, entry in self._entries.items()
                if path.startswith(prefix) and "/" not in path[len(prefix) :]
            ]
            files = [(path, entry) for path, entry in children if not entry.is_directory]
            directories = [(path, entry) for path, entry in children if entry.is_directory]
            listed = files + directories
        offset = 0 if page_token is None else int(page_token)
        width = page_size if page_size is not None else _FAKE_PAGE_SIZE
        page = listed[offset : offset + max(1, width)]
        self._listed_entries += len(page)
        next_token = str(offset + len(page)) if offset + len(page) < len(listed) else None
        return (
            [
                (path.rsplit("/", 1)[-1], entry.is_directory, entry.last_modified_ms)
                for path, entry in page
            ],
            next_token,
        )

    def list_directory_contents(
        self, directory_path: str, *, page_size: int | None = None, page_token: str | None = None
    ) -> Iterator[_DirectoryEntry]:
        directory_path = _normalized(directory_path)
        self._gated(directory_path)
        self._calls.append(f"list:{directory_path}")
        with self._lock:
            found = self._get(directory_path)
            if found is None or not found.is_directory:
                raise _sdk_errors().NotFound(f"no directory at {directory_path}")
            prefix = f"{directory_path}/"
            # Direct children only: nothing of the path reaches past the prefix.
            children = [
                (path, entry)
                for path, entry in self._entries.items()
                if path.startswith(prefix) and "/" not in path[len(prefix) :]
            ]
            # Files before directories, each in insertion order: never name order.
            files = [(path, entry) for path, entry in children if not entry.is_directory]
            directories = [(path, entry) for path, entry in children if entry.is_directory]
            listed = files + directories

        def iterate() -> Iterator[_DirectoryEntry]:
            for path, entry in listed:
                self._listed_entries += 1
                yield _DirectoryEntry(
                    name=path.rsplit("/", 1)[-1],
                    path=path,
                    is_directory=entry.is_directory,
                    size=len(entry.content),
                    last_modified=entry.last_modified_ms,
                )

        return iterate()


class FakeApiClient:
    """The request seam the store's own listing pagination uses: the
    directories endpoint, served a page at a time like the Files API."""

    def __init__(self, files: FakeDatabricksFiles) -> None:
        self._files = files

    def do(
        self,
        method: str,
        path: str | None = None,
        url: str | None = None,
        query: dict | None = None,
        headers: dict | None = None,
        **_kwargs: object,
    ) -> dict:
        assert method == "GET" and path is not None and path.startswith("/api/2.0/fs/directories")
        directory = urllib.parse.unquote(path[len("/api/2.0/fs/directories") :]) or "/"
        entries, next_token = self._files.list_page(
            directory,
            page_size=(query or {}).get("page_size"),
            page_token=(query or {}).get("page_token"),
        )
        return {
            "contents": [
                {"name": name, "is_directory": is_directory, "last_modified": stamp}
                for name, is_directory, stamp in entries
            ],
            "next_page_token": next_token,
        }


class FakeWorkspaceClient:
    """A ``WorkspaceClient`` whose ``files`` is a :class:`FakeDatabricksFiles`."""

    def __init__(self, files: FakeDatabricksFiles | None = None) -> None:
        self.files = files if files is not None else FakeDatabricksFiles()
        self.api_client = FakeApiClient(self.files)
        self.config = SimpleNamespace(workspace_id=None)


class _InProcessLease:
    """One open lock session of the in-process double.

    Everything the lease takes releases when it closes, as a Postgres
    transaction does, and a scope's takes when the scope closes, as a
    savepoint rollback does; the store layers re-entrancy per thread on top.
    """

    def __init__(self, locks: InProcessLocks) -> None:
        self._locks = locks
        self._taken: list[tuple[str, bool]] = []

    def open_scope(self) -> str:
        # The scope's mark: how many takes the lease held when it opened.
        return str(len(self._taken))

    def close_scope(self, mark: str) -> None:
        # Release the takes since the mark, as rolling back a savepoint does.
        index = int(mark)
        self._locks._release(self._taken[index:])
        del self._taken[index:]

    def acquire(
        self,
        requests: Sequence[tuple[str, bool]],
        *,
        timeout_s: float,
        savepoint: str | None = None,
    ) -> bool:
        # A zero timeout tries without waiting, as pg_try does. There is no
        # transaction to abort in-process, so a failed take inside a scope
        # changes nothing the savepoint protects on Postgres.
        deadline = time.monotonic() + (0 if timeout_s <= 0 else timeout_s)
        gained: list[tuple[str, bool]] = []
        for key, exclusive in requests:
            mode = next((held for held_key, held in self._taken if held_key == key), None)
            if mode is not None:
                # Re-entrant for this lease; an upgrade of its own shared hold is
                # as untakeable as it is on Postgres.
                if exclusive and not mode:
                    self._locks._release(gained)
                    return False
                continue
            if not self._locks._acquire(key, exclusive, deadline, self):
                self._locks._release(gained)
                return False
            gained.append((key, exclusive))
        self._taken.extend(gained)
        return True

    def keepalive(self) -> None:
        pass  # No session to keep alive in-process.

    def close(self) -> None:
        self._locks._release(self._taken)
        self._taken = []


class InProcessLocks:
    """Shared and exclusive per-key gates with a wait timeout, for one process.

    The double of the store's Postgres advisory locks: several holders share a
    key, an exclusive holder is alone, a wait past the timeout gives the whole
    acquisition up (the lease releases what it had taken), and a lease's locks
    release when it closes.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers: dict[str, int] = {}
        self._writers: dict[str, int] = {}

    def open_lease(self, query_name: str) -> _InProcessLease:
        return _InProcessLease(self)

    def _acquire(self, key: str, exclusive: bool, deadline: float, lease: _InProcessLease) -> bool:
        with self._condition:
            while True:
                if self._free(key, exclusive, lease):
                    if exclusive:
                        self._writers[key] = self._writers.get(key, 0) + 1
                    else:
                        self._readers[key] = self._readers.get(key, 0) + 1
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)

    def _free(self, key: str, exclusive: bool, lease: _InProcessLease) -> bool:
        # A lease re-acquiring its own shared hold proceeds, as a session does.
        if not exclusive and self._writers.get(key, 0) == 0:
            return True
        if self._held_only_by(key, lease):
            return True
        if exclusive:
            return key not in self._writers and self._readers.get(key, 0) == 0
        return key not in self._writers

    def _held_only_by(self, key: str, lease: _InProcessLease) -> bool:
        # Whether every current holder of the key is this lease: the double keeps
        # no per-holder ledger, so model it from the lease's own takes.
        return any(held_key == key for held_key, _ in lease._taken)

    def _release(self, taken: list[tuple[str, bool]]) -> None:
        with self._condition:
            for key, exclusive in reversed(taken):
                if exclusive:
                    self._writers[key] -= 1
                    if self._writers[key] <= 0:
                        del self._writers[key]
                else:
                    self._readers[key] -= 1
                    if self._readers[key] == 0:
                        del self._readers[key]
            self._condition.notify_all()


# The volume the tests stand a store on, under a reserved example catalog.
VOLUME_URI = "dbfs:/Volumes/test/main/spaces"
VOLUME_ROOT = "/Volumes/test/main/spaces"


# The PostgreSQL test database a run provides, if any. Volume stores the
# helper below makes without an explicit database take real advisory locks on
# it, and the engines they open are disposed after each test.
LOCK_DATABASE: list[str] = []
LOCK_ENGINES: list[Engine] = []


def make_volume_space_store(
    *,
    maintain: bool | Callable[[], bool] = True,
    upload_conflict_raises: type[Exception] | None = None,
    db_uri: str | None = None,
) -> tuple[DatabricksVolumeSpaceStore, FakeDatabricksFiles, InProcessLocks | Engine]:
    """A volume space store over the fake Files API.

    Locks are real advisory locks on a Postgres *db_uri*, or on the run's
    :data:`LOCK_DATABASE` (the stores-postgres lane); otherwise the
    in-process double. Returns ``(store, files, coordinator-or-engine)``.
    """

    from omnigent.stores.space_store.databricks_volume import (
        DatabricksVolumeSpaceStore as _VolumeSpaceStore,
    )

    files = FakeDatabricksFiles(upload_conflict_raises=upload_conflict_raises)
    owned = db_uri is None
    if owned and LOCK_DATABASE:
        db_uri = LOCK_DATABASE[0]
    if db_uri is not None:
        import sqlalchemy

        if sqlalchemy.engine.make_url(db_uri).get_backend_name() == "postgresql":
            engine = sqlalchemy.create_engine(db_uri)
            if owned:
                LOCK_ENGINES.append(engine)
            store = _VolumeSpaceStore(
                VOLUME_URI,
                engine=engine,
                workspace_client=FakeWorkspaceClient(files),
                maintain=maintain,
            )
            return store, files, engine
    locks = InProcessLocks()
    store = _VolumeSpaceStore(
        VOLUME_URI,
        lock_coordinator=locks,
        workspace_client=FakeWorkspaceClient(files),
        maintain=maintain,
    )
    return store, files, locks


@dataclass
class SpaceStoreCase:
    """One store under test, with the hooks its layout needs for a scenario.

    ``fake`` and ``locks`` are the volume store's; both are ``None`` for the
    local store, whose layout ``root`` names instead.
    """

    kind: str
    store: SpaceStore
    fake: FakeDatabricksFiles | None = None
    locks: InProcessLocks | None = None
    root: Path | None = None
    # The Postgres engine behind the store's real advisory locks, when the test
    # database is one; the case's teardown disposes it.
    engine: object | None = None

    def reopen(self) -> SpaceStore:
        """A second store over the same storage, as another process."""
        if self.kind == "local":
            from omnigent.stores.space_store.local import LocalSpaceStore

            return LocalSpaceStore(str(self.root))
        from omnigent.stores.space_store.databricks_volume import (
            DatabricksVolumeSpaceStore as _VolumeSpaceStore,
        )

        assert self.fake is not None
        if self.locks is not None:
            return _VolumeSpaceStore(
                VOLUME_URI,
                lock_coordinator=self.locks,
                workspace_client=FakeWorkspaceClient(self.fake),
            )
        return _VolumeSpaceStore(
            VOLUME_URI,
            engine=self.engine,
            workspace_client=FakeWorkspaceClient(self.fake),
        )

    def write_raw(self, path: str, data: bytes, *, last_modified_ms: int | None = None) -> None:
        """Place raw bytes at a storage path, as a stopped writer or corruption."""
        if self.kind == "local":
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        else:
            assert self.fake is not None
            self.fake.write_raw(path, data, last_modified_ms=last_modified_ms)

    def space_metadata_path(self, space_id: str) -> str:
        if self.kind == "local":
            return str(self.root / "spaces" / space_id / "space.json")
        return f"{VOLUME_ROOT}/spaces/{space_id}/space.json"

    def space_file_path(self, space_id: str, relative: str) -> str:
        if self.kind == "local":
            return str(self.root / "spaces" / space_id / "files" / relative)
        return f"{VOLUME_ROOT}/spaces/{space_id}/files/{relative}"

    def drain_to_completion(self, *, attempts: int = 10_000) -> None:
        """Run the backend's deferred cleanup, if it has one, until it is done.

        A stalled cleanup fails with what it left pending rather than hanging.
        """
        if self.kind == "volume":
            store = self.store
            for _ in range(attempts):
                store._drain_step()
                tree = self.fake.tree() if self.fake is not None else {}
                pending = [path for path, entry in tree.items() if "/.trash/" in path]
                if not pending:
                    break
            else:
                raise AssertionError(
                    f"the deferred cleanup stalled, leaving {len(pending)} "
                    f"pending entries, first: {pending[:3]}"
                )
        else:
            from omnigent.stores.space_store.local import LocalSpaceStore

            LocalSpaceStore(str(self.root))._empty_trash()

    def space_scope_files(self, space_id: str) -> list[str]:
        """Every file still stored under the space's scope, if any."""
        if self.kind == "local":
            root = self.root / "spaces" / space_id
            return sorted(str(path) for path in root.rglob("*") if path.is_file())
        assert self.fake is not None
        return [
            path
            for path, entry in self.fake.tree().items()
            if not entry.is_directory and f"/spaces/{space_id}/" in path
        ]

    def age_stale_marker(self, space_id: str, owner_id: str, registration: str | None) -> None:
        """Age a stale marker past the reclamation grace."""
        key = _user_key(owner_id, registration)
        if self.kind == "local":
            marker = self.root / "owners" / key / "s00000000" / space_id
            os.utime(marker, (1, 1))
            return
        assert self.fake is not None
        for path, entry in list(self.fake.tree().items()):
            if path.endswith(f"/{space_id}") and f"/owners/{key}/" in path:
                entry.last_modified_ms = 1

    def owner_markers(self, owner_id: str, registration: str | None = None) -> set[str]:
        """The owner's marker names, whichever segment holds them."""
        key = _user_key(owner_id, registration)
        if self.kind == "local":
            markers: set[str] = set()
            for segment in (self.root / "owners" / key).iterdir():
                if segment.is_dir():
                    markers.update(child.name for child in segment.iterdir())
            return markers
        assert self.fake is not None
        prefix = f"{VOLUME_ROOT}/owners/{key}/"
        return {
            path.rsplit("/", 1)[1]
            for path, entry in self.fake.tree().items()
            if path.startswith(prefix) and not entry.is_directory
        }

    def leave_stale_marker(self, space_id: str, owner_id: str, registration: str | None) -> None:
        """Put a deleted space's owner marker back, as a deletion that stopped."""
        key = _user_key(owner_id, registration)
        if self.kind == "local":
            owner_dir = self.root / "owners" / key
            (owner_dir / "s00000000").mkdir(parents=True, exist_ok=True)
            (owner_dir / "s00000000" / space_id).touch()
            return
        assert self.fake is not None
        # A stopped deletion leaves the marker wherever its segment was; the
        # first segment is where one that stopped even earlier leaves it.
        self.fake.write_raw(f"{VOLUME_ROOT}/owners/{key}/s00000000/{space_id}", b"")
