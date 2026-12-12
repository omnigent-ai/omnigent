"""Unity Catalog volume implementation of :class:`~omnigent.stores.space_store.SpaceStore`.

The interim store for a server deployed as a Databricks App, which runs on
Lakebase and a UC volume and has no shared file system for the local store
(``docs/DATABASE_BEST_PRACTICES.md``, "Storage layer and workload design":
one persistence path per workload). A database-backed store may replace it;
until then this one serves Spaces there with no schema change. Layout under
``storage_location`` (a ``dbfs:/Volumes/<catalog>/<schema>/<volume>/spaces``
URI)::

    spaces/<id>/space.json        # metadata, replaced atomically on rename
    spaces/<id>/files/...         # the space's SpaceFiles scope
    owners/<owner key>/head.json   # the owner's first and newest marker segments
    owners/<owner key>/sNNNNNNNN/<id>  # empty marker: which spaces a user owns
    users/<user key>/...          # one user's SpaceFiles scope (shelf, per-space folders)
    users/<user key>/.deleted     # tombstone: the scope is deleted, awaiting its drain
    .trash/<note id>               # JSON note of a subtree still to be drained

Owner and user keys are the same SHA-256 prefixes the local store uses, and
``space.json`` holds the same shape, so the two stores keep the same semantics.

The Files API has no rename and creates missing parents on every write, so
the guarantees the local store gets from the file system come from elsewhere:

- Coordination is Postgres transaction-scoped advisory locks
  (:func:`pg_advisory_xact_lock` and its shared twin). Every app instance
  serving one volume root must coordinate through the same database:
  advisory locks are per-database. The lock keys are hashes of the volume
  root, a namespace, a scope and a name — that derivation is a cross-version
  protocol, so it must not change while older and newer servers share a
  deployment. Writes take a shared lock on their scope and every ancestor
  directory, deletions the exclusive one on their target, which is what
  keeps a write from re-creating a directory a deletion is removing.
  ``exclusive(name)`` takes an exclusive lock in its own namespace, so a
  held record or queue lock never blocks unrelated file reads. Nested holds
  run in the thread's one open session, so a block that reads a subtree and
  then removes it — the document layer's record pattern — rides on its own
  earlier shared hold; concurrent readers of that subtree are then not
  excluded while it goes, which this interim store accepts.
- Deleting a space removes its metadata first, so the space is gone at once;
  the trash note goes last, so one only exists once the deletion it
  describes has committed. Every operation in a deleted space refuses
  first (the metadata is missing), and a deleted user scope refuses on its
  ``.deleted`` tombstone until a ``mkdirs`` clears it.
- A user scope's drain only removes files at or before its note's watermark,
  which the deletion read from the tombstone's own storage-side mtime, so a
  scope resurrected after its deletion keeps the new writes.

``delete_tree`` cannot defer the way the local store's rename does: the
document layer deletes a path and re-creates it at once, and without a
rename a later drain could not tell the new file from an old one at the same
path. It removes the whole subtree synchronously, bottom-up, under its
exclusive lock, keeping the lock's session alive between batches. That
leaves a known limitation of this interim store: a delete_tree larger than
a few hundred files takes one Files API call per file (about 200 ms each,
sequentially), holding its lock and one connection for the whole removal —
the guide's "Bound transactions and background jobs with batches as well"
rule is met by the deferred drain, but not by this synchronous one. A
Postgres lock queue can also convoy: shared readers queue behind a waiting
exclusive request on the same key until the wait's 5 s timeout.

A failed create leaves empty ``spaces/<id>`` directories behind until the
volume is cleaned by hand; a scope resurrected before its drain finished
still shows the deleted account's old files until the drain reaches them.
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import io
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy.exc import DBAPIError

from omnigent.stores.artifact_store.databricks_volumes import (
    _ensure_databricks_sdk,
    _parse_volume_root,
)
from omnigent.stores.space_store import (
    MAX_OWNED_PAGE_SIZE,
    SPACE_ID_PATTERN,
    BatchResult,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    Space,
    SpaceFiles,
    SpaceStore,
    StoreError,
    _decode_stored_json,
    _encode,
    _space_metadata,
    _space_record_from_metadata,
    _user_key,
    validate_relative_path,
)

if TYPE_CHECKING:
    from databricks.sdk import WorkspaceClient
    from sqlalchemy import Engine
    from sqlalchemy.orm import Session

    from omnigent.db.utils import NamedManagedSessionMaker

__all__ = ["AdvisoryLocks", "DatabricksVolumeSpaceStore"]

_LOG = logging.getLogger(__name__)

# Any store's ID form is read; this store creates 32 hex digits.
_SPACE_ID = SPACE_ID_PATTERN
_OWNER_CURSOR = re.compile(rf"(s[0-9]{{8}})/((?:{SPACE_ID_PATTERN.pattern})?)")
# How long any lock waits; past it a writer answers busy and exclusive() yields False.
_LOCK_WAIT_S = 5
# SQLSTATE of a lock_timeout expiry on an advisory lock request.
_LOCK_NOT_AVAILABLE = "55P03"
# Lock sessions per app instance: one connection per thread inside space work.
_LOCK_POOL_SIZE = 16
_LOCK_POOL_TIMEOUT_S = 15
# Marker files per owner segment, as in the local store.
_OWNER_SEGMENT_SIZE = 1000
# Missing owner segments one retirement skips before recording how far it got.
_HEAD_PROBES_PER_CALL = 8
# A marker younger than this is left alone: it may belong to a create that
# has written its marker but not its metadata yet.
_MARKER_GRACE_MS = 10_000
# Entries a deferred drain may look at per bounded step, and notes it drains.
_DRAIN_ENTRIES_PER_STEP = 64
_DRAIN_NOTES_PER_STEP = 8
# Notes one step may consider, past the busy ones other instances hold.
_DRAIN_NOTE_CANDIDATES = 32
# Files removed at once inside a deferred drain step, and a synchronous
# delete_tree's keepalive cadence.
_DRAIN_CONCURRENCY = 8

_LOCK_NS = "lock"
_PATH_NS = "path"
_TOMBSTONE = ".deleted"
_TRASH_DIR = ".trash"
_SPACES_DIR = "spaces"
_USERS_DIR = "users"
_OWNERS_DIR = "owners"
_FILES_DIR = "files"
_METADATA_FILE = "space.json"
_HEAD_FILE = "head.json"

_T = TypeVar("_T")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _lock_material(root: str, namespace: str, scope: str, name: str) -> str:
    # The root keeps two stores on different volumes from sharing a lock.
    return f"{root}\n{namespace}\n{scope}\n{name}"


def _valid_space_id(value: object) -> bool:
    return isinstance(value, str) and _SPACE_ID.fullmatch(value) is not None


def _errors():
    """The SDK's platform error classes, imported lazily like the artifact store."""
    from databricks.sdk.errors import platform

    return platform


class _AdvisoryLease:
    """One open lock session: take locks, keep it alive, close to release them all."""

    def __init__(self, session_cm: contextlib.AbstractContextManager, session: Session) -> None:
        self._session_cm = session_cm
        self._session = session

    def acquire(self, requests: Sequence[tuple[str, bool]], *, timeout_s: float) -> bool:
        """Take each (key, exclusive) lock in one statement; whether all were held."""
        from sqlalchemy import text

        columns = []
        params: dict[str, int] = {}
        for index, (key, exclusive) in enumerate(requests):
            function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
            columns.append(f"{function}(:key{index})")
            params[f"key{index}"] = AdvisoryLocks.lock_number(key)
        self._session.execute(
            text("SELECT set_config('lock_timeout', :ms, true)"),
            {"ms": str(int(timeout_s * 1000))},
        )
        try:
            self._session.execute(text("SELECT " + ", ".join(columns)), params)
        except DBAPIError as error:
            if getattr(getattr(error, "orig", None), "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                return False
            raise
        return True

    def keepalive(self) -> None:
        """One cheap statement, so an idle-in-transaction timeout cannot fire."""
        from sqlalchemy import text

        self._session.execute(text("SELECT 1"))

    def close(self) -> None:
        self._session_cm.__exit__(None, None, None)


class AdvisoryLocks:
    """Transaction-scoped Postgres advisory locks behind the store's coordination.

    A lease is one managed session: every lock the store takes on a thread
    lands in that thread's open lease, and all of them release when its
    outermost block ends, whichever way the session closes. Session-level
    advisory locks do not survive a connection pooler, so only the
    transaction-scoped calls are used.
    """

    def __init__(self, session_maker: NamedManagedSessionMaker) -> None:
        self._session_maker = session_maker

    def open_lease(self, query_name: str) -> _AdvisoryLease:
        session_cm = self._session_maker(f"{query_name}_locks")
        session = session_cm.__enter__()
        return _AdvisoryLease(session_cm, session)

    @staticmethod
    def lock_number(key: str) -> int:
        """The 64-bit advisory-lock number of a lock key."""
        return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big", signed=True)


class DatabricksVolumeSpaceStore(SpaceStore):
    """Spaces as files in a UC volume, coordinated by Postgres advisory locks."""

    def __init__(
        self,
        storage_location: str,
        db_uri: str | None = None,
        *,
        engine: Engine | None = None,
        workspace_client: WorkspaceClient | None = None,
        lock_coordinator: AdvisoryLocks | None = None,
        maintain: bool | Callable[[], bool] = True,
    ) -> None:
        """
        :param storage_location: A ``dbfs:/Volumes/<catalog>/<schema>/<volume>/spaces`` URI.
        :param db_uri: PostgreSQL database URI; its advisory locks coordinate the
            store. A dedicated small-pool engine is created lazily on first use,
            so a server with spaces off holds no connection for the store.
        :param engine: An already-built PostgreSQL engine, used as-is for locks.
        :param workspace_client: A client whose ``files`` API serves the volume; one
            built from ambient credentials when omitted.
        :param lock_coordinator: Locks to coordinate through instead of Postgres.
            For tests and stores on one process only.
        :param maintain: Whether later writes and deletions run the bounded drain
            of deleted scopes, read live each time: a bool, or a callable such as
            the spaces feature flag, so turning the feature off stops the cleanup.
        :raises ValueError: When neither a database nor a coordinator is given, or
            the engine's dialect is not PostgreSQL.
        """
        super().__init__(storage_location)
        self._root = _parse_volume_root(storage_location)
        self._maintain_flag = maintain if callable(maintain) else (lambda: bool(maintain))
        if lock_coordinator is None and engine is None and db_uri is None:
            raise ValueError("DatabricksVolumeSpaceStore needs a database or lock coordinator")
        if engine is not None and engine.dialect.name != "postgresql":
            raise ValueError(
                "DatabricksVolumeSpaceStore coordinates through PostgreSQL advisory "
                f"locks, not {engine.dialect.name!r}"
            )
        if db_uri is not None:
            from sqlalchemy.engine import make_url

            if make_url(db_uri).get_backend_name() != "postgresql":
                raise ValueError(
                    "DatabricksVolumeSpaceStore coordinates through PostgreSQL advisory "
                    f"locks, not {make_url(db_uri).get_backend_name()!r}"
                )
        # The lock engine is built on first use: nothing connects while the
        # spaces feature is off.
        self._coordinator = lock_coordinator
        self._engine = engine
        self._db_uri = db_uri
        self._bind_lock = threading.Lock()
        _ensure_databricks_sdk()
        if workspace_client is not None:
            self._client = workspace_client
        else:
            from databricks.sdk import WorkspaceClient

            self._client = WorkspaceClient()
        self._executor: ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()
        # This thread's open lease and the lock keys it holds, with how deeply.
        self._held = threading.local()

    def _lock_source(self) -> AdvisoryLocks:
        if self._coordinator is not None:
            return self._coordinator
        with self._bind_lock:
            if self._coordinator is None:
                from omnigent.db.utils import make_named_managed_session_maker

                if self._engine is None:
                    from omnigent.db.utils import create_small_pool_engine

                    self._engine = create_small_pool_engine(
                        self._db_uri or "",
                        pool_size=_LOCK_POOL_SIZE,
                        pool_timeout=_LOCK_POOL_TIMEOUT_S,
                    )
                self._coordinator = AdvisoryLocks(
                    make_named_managed_session_maker(
                        self._engine,
                        query_name_prefix="omnigent.space_store",
                        reuse_shared_reads=False,
                    )
                )
        return self._coordinator

    # ── Locking ──────────────────────────────────────────────

    def _lock_state(self) -> dict[str, object]:
        # "lease" is the thread's open session; "keys" the locks its live
        # blocks hold, each [depth, exclusive]; "sticky" the keys the lease
        # still holds after an inner block left — advisory locks taken in a
        # transaction only release with it.
        state = getattr(self._held, "state", None)
        if state is None:
            state = {"lease": None, "keys": {}, "sticky": {}}
            self._held.state = state
        return state  # type: ignore[no-any-return,unused-ignore]

    @contextlib.contextmanager
    def _hold(
        self,
        requests: Sequence[tuple[str, bool]],
        *,
        query_name: str,
        timeout_s: float | None = None,
    ) -> Iterator[bool]:
        """Hold the (key, exclusive) locks, covering nested takes of the same key.

        Nested holds run in the thread's already-open lease, taking one
        connection per thread however deep the nesting; the locks an inner
        hold took stay until the outermost block ends, which only lengthens
        every hold. A key the lease already holds — live or sticky — is
        covered without asking again, so a block that reads a subtree and
        then removes it (as the document layer does under a record lock)
        rides on its own shared hold: concurrent readers of that subtree are
        then not excluded while it goes, which this interim store accepts.
        """
        wait_s = _LOCK_WAIT_S if timeout_s is None else timeout_s
        state = self._lock_state()
        keys: dict[str, list] = state["keys"]  # type: ignore[assignment]
        sticky: dict[str, bool] = state["sticky"]  # type: ignore[assignment]
        covered = [key for key, _ in requests if key in keys or key in sticky]
        fresh = [
            (key, exclusive)
            for key, exclusive in requests
            if key not in keys and key not in sticky
        ]
        for key in covered:
            if key not in keys:
                # Only the sticky lease-held key covers this; depth tracks the
                # nesting, and the lock itself stays with the lease.
                keys[key] = [0, sticky.get(key, False)]
            keys[key][0] += 1
        if not fresh:
            try:
                yield True
            finally:
                self._release_covered(keys, covered)
            return
        lease: _AdvisoryLease | None = state["lease"]  # type: ignore[assignment]
        owns_lease = lease is None
        try:
            if lease is None:
                lease = self._lock_source().open_lease(query_name)
                state["lease"] = lease
            got = lease.acquire(fresh, timeout_s=wait_s)
        except StoreError:
            self._release_covered(keys, covered)
            raise
        except Exception as error:
            self._release_covered(keys, covered)
            self._close_owned_lease(state, lease, owns_lease)
            raise Conflict("The space locks are busy; try again", reason="busy") from error
        if not got:
            self._release_covered(keys, covered)
            self._close_owned_lease(state, lease, owns_lease)
            yield False
            return
        for key, exclusive in fresh:
            keys[key] = [1, exclusive]
            sticky[key] = exclusive
        try:
            yield True
        finally:
            for key, _ in fresh:
                keys.pop(key, None)
            self._release_covered(keys, covered)
            self._close_owned_lease(state, lease, owns_lease)

    @staticmethod
    def _release_covered(keys: dict[str, list], covered: Sequence[str]) -> None:
        for key in covered:
            entry = keys.get(key)
            if entry is not None:
                entry[0] -= 1
                if entry[0] <= 0:
                    keys.pop(key, None)  # the lease keeps holding it

    def _close_owned_lease(
        self, state: dict[str, object], lease: object = None, owns_lease: bool = True
    ) -> None:
        if not owns_lease:
            return
        state["lease"] = None
        state["sticky"] = {}
        if lease is not None:
            with contextlib.suppress(Exception):
                lease.close()  # type: ignore[attr-defined]

    def _current_lease(self) -> object:
        """This thread's open lease, for keeping a long hold's session alive."""
        return self._lock_state()["lease"]

    @contextlib.contextmanager
    def _name_lock(
        self, scope: str, name: str, *, query_name: str, timeout_s: float | None = None
    ) -> Iterator[bool]:
        """An ``exclusive(name)`` lock, in the namespace apart from path locks."""
        key = _lock_material(self._root, _LOCK_NS, scope, name)
        with self._hold([(key, True)], query_name=query_name, timeout_s=timeout_s) as held:
            yield held

    @contextlib.contextmanager
    def _hold_path(
        self, scope: str, segments: Sequence[str], *, query_name: str
    ) -> Iterator[bool]:
        """Shared locks on the scope and each ancestor directory, in path order.

        :param segments: The whole path's segments; the last one is a directory
            being listed or the target of a deletion, and is locked too.
        """
        keys = [_lock_material(self._root, _PATH_NS, scope, "")]
        walked = ""
        for part in segments:
            walked = f"{walked}/{part}" if walked else part
            keys.append(_lock_material(self._root, _PATH_NS, scope, walked))
        with self._hold([(key, False) for key in keys], query_name=query_name) as held:
            yield held

    @contextlib.contextmanager
    def _hold_exclusive_path(
        self, scope: str, segments: Sequence[str], *, query_name: str
    ) -> Iterator[bool]:
        """Shared locks on the ancestors and the exclusive one on the whole path."""
        keys = [_lock_material(self._root, _PATH_NS, scope, "")]
        walked = ""
        for part in segments:
            walked = f"{walked}/{part}" if walked else part
            keys.append(_lock_material(self._root, _PATH_NS, scope, walked))
        requests = [(key, False) for key in keys[:-1]]
        requests.append((keys[-1], True))
        with self._hold(requests, query_name=query_name) as held:
            yield held

    @staticmethod
    def _busy() -> Conflict:
        return Conflict("The space files are busy; try again", reason="busy")

    # ── Files API plumbing ──────────────────────────────────

    def _join(self, *parts: str) -> str:
        return "/".join((self._root, *parts))

    def _download(self, path: str) -> bytes:
        response = self._try_download(path)
        if response is None:
            raise NotFound("Space file not found") from None
        return response

    def _try_download(self, path: str) -> bytes | None:
        errors = _errors()
        try:
            response = self._client.files.download(path)
        except errors.NotFound:
            return None
        contents = response.contents
        return contents.read() if contents is not None else b""

    def _upload(self, path: str, data: bytes, *, overwrite: bool = False) -> None:
        payload = io.BytesIO(data)
        try:
            self._client.files.upload(path, payload, overwrite=overwrite)
        except TypeError:
            # Some SDK versions fail reporting an upload with a TypeError from
            # their request logger; the upload itself is worth one retry.
            payload.seek(0)
            self._client.files.upload(path, payload, overwrite=overwrite)

    def _upload_create_only(self, path: str, data: bytes) -> bool:
        """Upload create-only; ``False`` when the path already holds anything."""
        errors = _errors()
        payload = io.BytesIO(data)
        try:
            self._client.files.upload(path, payload, overwrite=False)
            return True
        except (errors.AlreadyExists, errors.ResourceConflict):
            # ResourceConflict is a directory at the path; the server rejects it.
            return False
        except TypeError:
            if self._file_exists(path) or self._directory_exists(path):
                return False
            payload.seek(0)
            try:
                self._client.files.upload(path, payload, overwrite=False)
                return True
            except (errors.AlreadyExists, errors.ResourceConflict):
                return False

    def _delete_file(self, path: str) -> None:
        """Remove one file, tolerating its absence."""
        errors = _errors()
        with contextlib.suppress(errors.NotFound):
            self._client.files.delete(path)

    def _delete_directory(self, path: str) -> bool:
        """Remove an empty directory.

        ``True`` when it is gone (removed, or was already missing); ``False``
        when it still holds entries, as one a concurrent write re-created.
        """
        errors = _errors()
        try:
            self._client.files.delete_directory(path)
        except (errors.BadRequest, errors.AlreadyExists):
            return False
        except errors.NotFound:
            return True
        return True

    def _directory_exists(self, path: str) -> bool:
        errors = _errors()
        try:
            self._client.files.get_directory_metadata(path)
        except errors.NotFound:
            return False
        return True

    def _file_exists(self, path: str) -> bool:
        errors = _errors()
        try:
            self._client.files.get_metadata(path)
        except errors.NotFound:
            return False
        return True

    def _list_directory(
        self, path: str, *, bound: int | None = None
    ) -> list[tuple[str, bool, int | None]]:
        """A directory's (name, is_directory, last_modified) entries.

        The Files API lists files before directories and not by name, so callers
        sort what they need; the mtime is the drain's watermark check. *bound*
        caps how many entries one call may look at, so a huge directory costs
        no more than its budget.
        """
        errors = _errors()
        try:
            listing = self._client.files.list_directory_contents(path)
            if bound is None:
                entries = list(listing)
            else:
                entries = []
                for entry in listing:
                    entries.append(entry)
                    if len(entries) >= bound:
                        break
        except errors.NotFound:
            raise NotFound("Space directory not found") from None
        return [
            (entry.name or "", bool(entry.is_directory), entry.last_modified) for entry in entries
        ]

    def _together(self, calls: Sequence[Callable[[], _T]]) -> list[_T]:
        """Run independent reads at once; the first failure stops the batch."""
        if not calls:
            return []
        if len(calls) == 1:
            return [calls[0]()]
        if self._executor is None:
            with self._executor_lock:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=_DRAIN_CONCURRENCY, thread_name_prefix="space-store"
                    )
        futures = [self._executor.submit(call) for call in calls]
        try:
            return [future.result() for future in futures]
        finally:
            for future in futures:
                future.cancel()

    def _run(self, calls: Sequence[Callable[[], None]]) -> None:
        """Run independent calls concurrently; the first failure stops the batch."""
        self._together(calls)

    # ── Scope liveness ──────────────────────────────────────

    def _tombstone_mtime(self, scope_path: str) -> int | None:
        """The storage-side mtime of a scope's tombstone, the drain's watermark.

        Read from the directory listing, the same clock the drain compares
        files against, so no app-versus-storage skew widens the window.
        """
        try:
            entries = self._list_directory(scope_path)
        except NotFound:
            return None
        for name, is_dir, last_modified in entries:
            if name == _TOMBSTONE and not is_dir and last_modified is not None:
                return last_modified
        return None

    # ── SpaceFiles ──────────────────────────────────────────

    def _files(self, scope: str, *, create_root: bool, user_key: str | None = None) -> SpaceFiles:
        return _VolumeSpaceFiles(self, scope, create_root=create_root, user_key=user_key)

    # ── SpaceStore ──────────────────────────────────────────

    def create(self, owner_id: str, name: str, *, owner_registration: str | None = None) -> Space:
        space = Space(
            id=uuid.uuid4().hex,
            owner_id=owner_id,
            name=name,
            created_at=time.time(),
            owner_registration=owner_registration,
        )
        owner_dir = self._owner_dir(owner_id, owner_registration)
        # The marker goes first, so a create that stops anywhere leaves at most a
        # stray marker, which the next owner page repairs — never a space the
        # owner pages can't see.
        with self._owner_index(owner_dir, query_name="create_space"):
            segment = self._segment_with_room(owner_dir)
            self._upload_create_only(self._join(owner_dir, segment, space.id), b"")
        marker = self._join(owner_dir, segment, space.id)
        try:
            self._client.files.create_directory(self._join(_SPACES_DIR, space.id, _FILES_DIR))
            self._upload(
                self._join(_SPACES_DIR, space.id, _METADATA_FILE),
                _encode(_space_metadata(space, segment)),
            )
        except BaseException:
            # The half-made space was never handed to anyone; leave no trace the
            # volume can hold, though a crash (no except) may leave empty dirs.
            with contextlib.suppress(Exception):
                self._delete_file(marker)
            with contextlib.suppress(Exception):
                self._delete_directory(self._join(_SPACES_DIR, space.id, _FILES_DIR))
                self._delete_directory(self._join(_SPACES_DIR, space.id))
            raise
        self._drain_piggyback()
        return space

    def _read_record(self, space_id: str) -> tuple[Space, str] | None:
        """The space and the owner segment holding its marker."""
        if not _valid_space_id(space_id):
            return None
        raw = self._try_download(self._join(_SPACES_DIR, space_id, _METADATA_FILE))
        if raw is None:
            return None
        return _space_record_from_metadata(space_id, _decode_stored_json(raw))

    def get(self, space_id: str) -> Space | None:
        found = self._read_record(space_id)
        return found[0] if found is not None else None

    def get_many(self, space_ids: Iterable[str]) -> dict[str, Space]:
        """The existing spaces among the IDs, read concurrently (each is a download)."""
        wanted = [space_id for space_id in dict.fromkeys(space_ids) if _valid_space_id(space_id)]
        return self._read_many(wanted)

    def _read_many(self, space_ids: Sequence[str]) -> dict[str, Space]:
        records: dict[str, Space] = {}
        lock = threading.Lock()

        def read(space_id: str) -> None:
            found = self._read_record(space_id)
            if found is not None:
                with lock:
                    records[space_id] = found[0]

        self._run([lambda space_id=space_id: read(space_id) for space_id in space_ids])
        return records

    def rename(self, space_id: str, name: str) -> Space | None:
        if not _valid_space_id(space_id):
            return None
        scope = f"{_SPACES_DIR}/{space_id}/{_FILES_DIR}"
        # The scope's shared lock keeps the rename out from under a deletion,
        # which would otherwise remove the metadata the rename brings back.
        with self._hold_path(scope, (), query_name="rename_space") as held:
            if not held:
                raise self._busy()
            found = self._read_record(space_id)
            if found is None:
                return None
            current, segment = found
            renamed = Space(
                current.id, current.owner_id, name, current.created_at, current.owner_registration
            )
            self._upload(
                self._join(_SPACES_DIR, space_id, _METADATA_FILE),
                _encode(_space_metadata(renamed, segment)),
                overwrite=True,
            )
        return renamed

    def delete(self, space_id: str) -> bool:
        if not _valid_space_id(space_id):
            return False
        scope = f"{_SPACES_DIR}/{space_id}/{_FILES_DIR}"
        with self._hold_exclusive_path(scope, (), query_name="delete_space") as held:
            if not held:
                raise self._busy()
            found = self._read_record(space_id)
            if found is None:
                return False
            space, segment = found
            self._delete_file(self._join(_SPACES_DIR, space_id, _METADATA_FILE))
        owner_dir = self._owner_dir(space.owner_id, space.owner_registration)
        self._delete_file(self._join(owner_dir, segment, space_id))
        # The delete has committed: a busy owner index only puts off retiring the
        # emptied segment, which a later delete or page does.
        with contextlib.suppress(Conflict, NotFound):
            if not self._list_directory(self._join(owner_dir, segment)):
                self._drop_empty_segment(owner_dir, segment)
        # The note goes last, isolated like the drain: it only describes cleanup
        # of a deletion that already committed, so its failure costs files, not
        # the caller's answer.
        self._note_trash(f"{_SPACES_DIR}/{space_id}", before_ms=1 << 62)
        self._drain_piggyback()
        return True

    def space_files(self, space_id: str) -> SpaceFiles:
        if not _valid_space_id(space_id):
            raise NotFound("Space not found")
        return self._files(f"{_SPACES_DIR}/{space_id}/{_FILES_DIR}", create_root=False)

    def user_files(self, user_id: str, *, owner_registration: str | None = None) -> SpaceFiles:
        user_key = self._user_dir_name(user_id, owner_registration)
        return self._files(f"{_USERS_DIR}/{user_key}", create_root=True, user_key=user_key)

    def delete_user_files(self, user_id: str, *, owner_registration: str | None = None) -> None:
        user_key = self._user_dir_name(user_id, owner_registration)
        scope_path = self._join(_USERS_DIR, user_key)
        with self._hold_exclusive_path(
            f"{_USERS_DIR}/{user_key}", (), query_name="delete_user_files"
        ) as held:
            if not held:
                raise self._busy()
            # The tombstone goes first: from here on the scope reads as gone, and
            # its own storage-side mtime is the drain's watermark.
            self._upload(scope_path + "/" + _TOMBSTONE, b"", overwrite=True)
            before_ms = self._tombstone_mtime(scope_path)
        if before_ms is not None:
            self._note_trash(f"{_USERS_DIR}/{user_key}", before_ms=before_ms)
        else:
            _LOG.warning("A deleted user scope's watermark could not be read; its files remain")
        self._drain_piggyback()

    def list_owned_page(
        self,
        owner_id: str,
        *,
        limit: int,
        after: str | None = None,
        owner_registration: str | None = None,
    ) -> tuple[list[Space], str | None]:
        if type(limit) is not int or not 1 <= limit <= MAX_OWNED_PAGE_SIZE:
            raise InvalidInput(f"limit must be an integer in 1..{MAX_OWNED_PAGE_SIZE}")
        owner_dir = self._owner_dir(owner_id, owner_registration)
        first, last, _ = self._read_head(owner_dir)
        start_number, start_id = first, ""
        if after is not None:
            match = _OWNER_CURSOR.fullmatch(after) if isinstance(after, str) else None
            if match is None:
                raise InvalidInput("Invalid cursor")
            start_number, start_id = max(int(match.group(1)[1:]), first), match.group(2)
            if int(match.group(1)[1:]) < first:
                start_id = ""
        owned: list[Space] = []
        # Markers can outlive a deletion that stopped half-way; they cost a read but
        # no slot, and are removed as they are found.
        reads_left = 2 * limit
        # Bounded work per page: at most two segments listed and 2 * limit metadata
        # reads, in waves of `limit` so a page of live spaces costs one per space;
        # a page can come back short or empty and still continue.
        for number in range(start_number, min(start_number + 2, last + 1)):
            segment = self._segment_name(number)
            try:
                entries = self._list_directory(self._join(owner_dir, segment))
            except NotFound:
                entries = []
            markers = sorted(
                (name, last_modified)
                for name, _, last_modified in entries
                if _SPACE_ID.fullmatch(name)
            )
            last_read = start_id if number == start_number else ""
            if last_read:
                markers = [marker for marker in markers if marker[0] > last_read]
            elif not markers:
                self._drop_empty_segment(owner_dir, segment)
            candidates = markers[:reads_left]
            while candidates and len(owned) < limit and reads_left > 0:
                wave, candidates = candidates[:limit], candidates[limit:]
                records = self._read_many([name for name, _ in wave])
                for name, last_modified in wave:
                    if len(owned) == limit or reads_left == 0:
                        return owned, f"{segment}/{last_read}"
                    reads_left -= 1
                    last_read = name
                    found = records.get(name)
                    if (
                        found is not None
                        and found.owner_id == owner_id
                        and found.owner_registration == owner_registration
                    ):
                        owned.append(found)
                        continue
                    # Young markers may belong to a create between its marker and
                    # its metadata; only old ones are surely stale.
                    if last_modified is None or _now_ms() - last_modified > _MARKER_GRACE_MS:
                        self._delete_file(self._join(owner_dir, segment, name))
            if number < last and (len(owned) == limit or reads_left == 0 or number > start_number):
                return owned, f"{self._segment_name(number + 1)}/"
        return owned, None

    # ── Owner index ─────────────────────────────────────────

    def _owner_dir(self, owner_id: str, registration: str | None = None) -> str:
        return f"{_OWNERS_DIR}/{self._user_dir_name(owner_id, registration)}"

    @staticmethod
    def _user_dir_name(user_id: str, registration: str | None) -> str:
        return _user_key(user_id, registration)

    @staticmethod
    def _segment_name(number: int) -> str:
        return f"s{number:08d}"

    def _read_head(self, owner_dir: str) -> tuple[int, int, bool]:
        """The owner's first and newest segment numbers, and whether a head file
        exists; ``(0, 0, False)`` for a new owner."""
        raw = self._try_download(self._join(owner_dir, _HEAD_FILE))
        if raw is None:
            return 0, 0, False
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise CorruptData("Invalid space owner index") from exc
        first = value.get("first") if isinstance(value, dict) else None
        last = value.get("last") if isinstance(value, dict) else None
        if type(first) is not int or type(last) is not int or not 0 <= first <= last:
            raise CorruptData("Invalid space owner index")
        return first, last, True

    def _write_head(self, owner_dir: str, first: int, last: int) -> None:
        self._upload(
            self._join(owner_dir, _HEAD_FILE),
            json.dumps({"first": first, "last": last}).encode("utf-8"),
            overwrite=True,
        )

    @contextlib.contextmanager
    def _owner_index(self, owner_dir: str, *, query_name: str) -> Iterator[None]:
        """Hold an owner's head for a read-modify-write, across every process."""
        with self._name_lock(owner_dir, "index", query_name=query_name) as held:
            if not held:
                # Another process holds it: the caller's retryable busy answer.
                raise Conflict("The space owner index is busy; try again", reason="busy")
            yield

    def _segment_with_room(self, owner_dir: str) -> str:
        first, last, exists = self._read_head(owner_dir)
        newest = self._segment_name(last)
        try:
            used = len(self._list_directory(self._join(owner_dir, newest)))
        except NotFound:
            used = 0
        if used < _OWNER_SEGMENT_SIZE:
            if not exists:
                self._write_head(owner_dir, first, last)
            return newest
        self._write_head(owner_dir, first, last + 1)
        return self._segment_name(last + 1)

    def _drop_empty_segment(self, owner_dir: str, segment: str) -> None:
        """Remove an emptied segment before the newest, moving the first one on past it."""
        with self._owner_index(owner_dir, query_name="retire_owner_segment"):
            first, last, _ = self._read_head(owner_dir)
            number = int(segment[1:])
            if number >= last:
                return
            if not self._delete_directory(self._join(owner_dir, segment)):
                return  # A space was added to it meanwhile.
            if number == first:
                # At most _HEAD_PROBES_PER_CALL missing segments are skipped per
                # call, and the head records how far this got.
                following = first + 1
                probes = 0
                while (
                    following < last
                    and probes < _HEAD_PROBES_PER_CALL
                    and not self._directory_exists(
                        self._join(owner_dir, self._segment_name(following))
                    )
                ):
                    following += 1
                    probes += 1
                self._write_head(owner_dir, following, last)

    # ── Deferred drain ──────────────────────────────────────

    def _note_trash(self, subtree: str, *, before_ms: int) -> None:
        """Record a note of a subtree whose files drain later.

        The note only describes cleanup of a deletion that has committed, so a
        failure to record it costs the files, not any caller's answer.
        """
        try:
            self._upload_create_only(
                self._join(_TRASH_DIR, uuid.uuid4().hex),
                json.dumps({"path": subtree, "before_ms": before_ms}).encode("utf-8"),
            )
        except Exception:  # noqa: BLE001 — the note only describes cleanup
            _LOG.warning("A deleted scope's cleanup note could not be recorded", exc_info=True)

    def _drain_piggyback(self) -> None:
        """One bounded drain step after a committed operation.

        Never fails the operation it follows: the step's work is cleanup, and
        the next one goes on from wherever this stopped, like the local store's
        sweep. Read live, so turning the spaces feature off stops the cleanup.
        """
        if not self._maintain_flag():
            return
        try:
            self._drain_step()
        except Exception:  # noqa: BLE001 — the step only cleans up; it continues later
            _LOG.warning("A space cleanup step failed; it continues later", exc_info=True)

    def _drain_step(self, budget: int | None = None) -> int:
        """One bounded step of the deferred drain; how many entries it removed.

        Each note is held by one instance at a time, so app replicas divide the
        work instead of piling onto the same first notes.
        """
        remaining = _DRAIN_ENTRIES_PER_STEP if budget is None else budget
        removed = 0
        drained = 0
        try:
            candidates = self._list_directory(self._join(_TRASH_DIR), bound=_DRAIN_NOTE_CANDIDATES)
        except NotFound:
            return 0
        for note, is_dir, _ in candidates:
            if remaining <= 0 or drained >= _DRAIN_NOTES_PER_STEP:
                break
            if is_dir:
                continue
            with self._name_lock(
                _TRASH_DIR,
                f"note/{note}",
                query_name="drain_trash_note",
                timeout_s=0,
            ) as held:
                if not held:
                    continue  # Another instance is draining this note.
                step, complete = self._drain_note(note, remaining)
                drained += 1
                removed += step
                remaining -= step
                if complete:
                    self._delete_file(self._join(_TRASH_DIR, note))
        return removed

    def _drain_note(self, note: str, budget: int) -> tuple[int, bool]:
        """Drain one note's subtree within *budget*; (entries removed, complete)."""
        try:
            value = _decode_stored_json(self._download(self._join(_TRASH_DIR, note)))
            subtree, before_ms = value.get("path"), value.get("before_ms")
            if not isinstance(subtree, str) or not isinstance(before_ms, int):
                raise CorruptData("Invalid space trash note")
        except NotFound:
            return 0, True
        except CorruptData:
            self._delete_file(self._join(_TRASH_DIR, note))
            return 0, True
        if subtree.startswith(f"{_SPACES_DIR}/") and self._file_exists(
            self._join(subtree, _METADATA_FILE)
        ):
            # The note describes a deletion that never committed; the space is live.
            self._delete_file(self._join(_TRASH_DIR, note))
            return 0, True
        return self._drain_subtree(
            self._join(subtree),
            before_ms,
            budget,
            # A user scope's root outlives its drain: a resurrected scope reuses it.
            keep_root=subtree.startswith(f"{_USERS_DIR}/"),
        )

    def _drain_subtree(
        self,
        subtree: str,
        before_ms: int,
        budget: int,
        *,
        keep_root: bool = False,
        sequential: bool = False,
        keepalive: object = None,
    ) -> tuple[int, bool]:
        """Remove a subtree's entries at or before the watermark, bottom-up.

        Every entry the step looks at counts against *budget*, listings
        included, so a huge directory costs no more than its budget and the
        next step resumes where it stopped. With *sequential*, files go one
        at a time and *keepalive* is pinged every few entries, holding one
        lock session over a synchronous delete_tree.

        :returns: How many entries went, and whether nothing of the watermark's
            side is left: the subtree is gone, or holds only newer entries.
        """
        stack = [subtree]
        # Directories already left behind with only newer entries: their parent
        # must not keep re-visiting them, or a finished pass would never end.
        finished: set[str] = set()
        # Whether every directory this step listed was listed whole; a listing
        # that stopped at the budget means more entries may remain.
        listed_all = True
        # Whether a pushed directory predates the watermark, so it may go once
        # emptied; the root itself has no parent listing and always may.
        old_dirs = {subtree: True}
        removed = examined = 0

        def is_old(last_modified: int | None) -> bool:
            # Strictly before: a file written in the same millisecond as the
            # watermark stays behind (a leak, never a new file taken).
            return last_modified is None or last_modified < before_ms

        while stack and examined < budget:
            top = stack[-1]
            bound = budget - examined
            entries = self._list_directory(top, bound=bound)
            if len(entries) >= bound:
                listed_all = False
            examined += len(entries)
            directories = [
                (name, last_modified)
                for name, is_dir, last_modified in entries
                if is_dir and f"{top}/{name}" not in finished
            ]
            files = [
                (name, last_modified)
                for name, is_dir, last_modified in entries
                if not is_dir and name != _TOMBSTONE and is_old(last_modified)
            ]
            if sequential:
                for count, (name, _) in enumerate(files, removed + 1):
                    self._delete_file(f"{top}/{name}")
                    if keepalive is not None and count % _DRAIN_CONCURRENCY == 0:
                        self._keepalive_or_fail(keepalive)
            else:
                base = top
                self._run(
                    [
                        lambda name=name, base=base: self._delete_file(f"{base}/{name}")
                        for name, _ in files
                    ]
                )
            removed += len(files)
            if directories:
                # Deeper first; this directory is revisited once they are gone.
                for name, last_modified in directories:
                    child = f"{top}/{name}"
                    stack.append(child)
                    old_dirs[child] = is_old(last_modified)
                continue
            if not listed_all and len(entries) >= bound:
                # This listing stopped at the budget; more entries may remain.
                return removed, False
            # Every entry was seen: an emptied old directory goes, and one from
            # after the watermark (as a resurrecting mkdirs made) stays with
            # whatever newer content it holds.
            if (not keep_root or top != subtree) and old_dirs.get(top, True):
                self._delete_directory(top)
            stack.pop()
            finished.add(top)
        return removed, not stack and listed_all

    def _keepalive_or_fail(self, keepalive: object) -> None:
        """Ping the lock's session; a lost lock fails the deletion, not data."""
        try:
            keepalive.keepalive()  # type: ignore[attr-defined]
        except Exception as error:
            raise Conflict("The deletion's lock was lost; try again", reason="busy") from error

    def close(self) -> None:
        """Release the store's pooled resources; the store is unusable afterwards."""
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None


class _VolumeSpaceFiles(SpaceFiles):
    """Create-only JSON files under one volume directory (see module docstring)."""

    supports_delete = True
    # Each read is a Files API call, so a batch answers its paths together.
    batches_reads = True

    def __init__(
        self,
        store: DatabricksVolumeSpaceStore,
        scope: str,
        *,
        create_root: bool,
        user_key: str | None = None,
    ) -> None:
        """
        :param store: The owning store.
        :param scope: The scope's directory path relative to the store root.
        :param create_root: Create the scope on its first ``mkdirs``, as for a user's
            scope. A space's scope exists while the space does: a write racing its
            deletion must not bring the directory back.
        :param user_key: The user's directory key, for the tombstone check.
        """
        self._store = store
        self._scope = scope
        self._create_root = create_root
        self._user_key = user_key

    @property
    def _scope_root(self) -> str:
        return self._store._join(self._scope)

    def _scope_alive(self) -> bool:
        """Whether the scope still exists: its space is live, or it has no tombstone."""
        if self._user_key is not None:
            return not self._store._file_exists(
                self._store._join(_USERS_DIR, self._user_key, _TOMBSTONE)
            )
        space_id = self._scope.split("/")[1]
        return self._store._file_exists(self._store._join(_SPACES_DIR, space_id, _METADATA_FILE))

    def _require_alive(self) -> None:
        if not self._scope_alive():
            if self._user_key is not None:
                raise NotFound("Space directory not found")
            raise NotFound("Space not found")

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        with self._store._name_lock(self._scope, name, query_name="lock_space_scope") as held:
            yield held

    def read_json(self, path: str) -> dict:
        parts = validate_relative_path(path)
        target = self._scope_root + "/" + "/".join(parts)
        with self._store._hold_path(self._scope, parts[:-1], query_name="read_space_file") as held:
            if not held:
                raise self._store._busy()
            # The scope check, the download and the directory probe run together:
            # a directory at the path reads as corrupt, as in the local store.
            raw, is_directory, alive = self._store._together(
                [
                    lambda: self._store._try_download(target),
                    lambda: self._store._directory_exists(target),
                    self._scope_alive,
                ]
            )
        if not alive:
            self._require_alive()
        if is_directory and raw is None:
            raise CorruptData("Expected a space file, found a directory") from None
        if raw is None:
            raise NotFound("Space file not found") from None
        assert isinstance(raw, bytes)
        return _decode_stored_json(raw)

    def create_json(self, path: str, value: dict) -> None:
        parts = validate_relative_path(path)
        encoded = _encode(value)
        target = self._scope_root + "/" + "/".join(parts)
        parent = "/".join(parts[:-1])
        with self._store._hold_path(
            self._scope, parts[:-1], query_name="create_space_file"
        ) as held:
            if not held:
                raise self._store._busy()
            parent_path = self._scope_root + "/" + parent if parent else self._scope_root
            # The scope check and the parent check run together; the parent must
            # exist, since upload would silently create it.
            parent_exists, alive = self._store._together(
                [
                    lambda: self._store._directory_exists(parent_path),
                    self._scope_alive,
                ]
            )
            if not alive:
                self._require_alive()
            if not parent_exists:
                raise NotFound("Space directory not found")
            if not self._store._upload_create_only(target, encoded):
                raise Conflict("Space file already exists", reason="already_exists")

    def list_paths(self, path: str) -> list[str]:
        parts = validate_relative_path(path)
        with self._store._hold_path(self._scope, parts, query_name="list_space_directory") as held:
            if not held:
                raise self._store._busy()
            entries = self._listed(parts)
        return sorted(name for name, _, _ in entries)

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        parts = validate_relative_path(path)
        with self._store._hold_path(self._scope, parts, query_name="list_space_directory") as held:
            if not held:
                raise self._store._busy()
            entries = self._listed(parts)
        names = [name for name, _, _ in entries if after is None or name > after]
        wanted = heapq.nsmallest(limit + 1, names)
        return wanted[:limit], len(wanted) > limit

    def _listed(self, parts: Sequence[str]) -> list[tuple[str, bool, int | None]]:
        """The directory's entries, with the scope's liveness checked alongside."""
        holder: list[list[tuple[str, bool, int | None]]] = []

        def listing() -> None:
            # A missing directory raises through, as the contract's NotFound.
            holder.append(self._store._list_directory(self._scope_root + "/" + "/".join(parts)))

        _, alive = self._store._together([listing, self._scope_alive])
        if not alive:
            self._require_alive()
        return holder[0]

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """Read several JSON objects from one lock session, the paths answered together.

        Each path's outcome is exactly its one-at-a-time read's: its own
        refusal, its own missing file, its own damaged content. A lock the
        batch cannot take reports busy for each valid path, as each read alone
        would.
        """
        return self._read_batch(paths, self._read_one, last_segment_locked=False)

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """List several directories from one lock session, the paths answered together."""
        return self._read_batch(paths, self._list_one, last_segment_locked=True)

    def _read_batch(
        self,
        paths: Sequence[str],
        read_one: Callable[[Sequence[str]], Any],
        *,
        last_segment_locked: bool,
    ) -> list[BatchResult]:
        """Answer each path as reading it alone does, one lock session for all of them.

        An invalid path reports its own refusal without issuing a call. The
        valid ones share one lock over the union of their ancestor
        directories — a locked-out batch reports busy per path — and the scope
        is checked once: it is the same scope, so every path's read alone
        would give the same answer. The paths' calls run together on the
        store's bounded read pool.
        """
        outcomes: list[BatchResult | None] = [None] * len(paths)
        entries: list[tuple[int, tuple[str, ...]]] = []
        for index, path in enumerate(paths):
            try:
                entries.append((index, validate_relative_path(path)))
            except InvalidInput as error:
                outcomes[index] = BatchResult(error=error)
        if not entries:
            return [outcome or BatchResult() for outcome in outcomes]
        keys = {_lock_material(self._store._root, _PATH_NS, self._scope, "")}
        for _, parts in entries:
            walked = ""
            depth = len(parts) if last_segment_locked else len(parts) - 1
            for part in parts[:depth]:
                walked = f"{walked}/{part}" if walked else part
                keys.add(_lock_material(self._store._root, _PATH_NS, self._scope, walked))
        requests = [(key, False) for key in sorted(keys)]
        with self._store._hold(requests, query_name="read_space_files_batch") as held:
            if not held:
                busy = self._store._busy()
                for index, _ in entries:
                    outcomes[index] = BatchResult(error=busy)
            elif not self._scope_alive():
                message = "Space directory not found" if self._user_key else "Space not found"
                refusal = NotFound(message)
                for index, _ in entries:
                    outcomes[index] = BatchResult(error=refusal)
            else:
                # One task per path on the store's bounded pool; each task's
                # calls run in its own order, so one path's damage never holds
                # another's answer.
                def read_at(parts: tuple[str, ...]) -> BatchResult:
                    try:
                        return BatchResult(value=read_one(parts))
                    except Exception as error:  # noqa: BLE001 - reported per path
                        return BatchResult(error=error)

                answers = self._store._together(
                    [lambda parts=parts: read_at(parts) for _, parts in entries]
                )
                for (index, _), answer in zip(entries, answers, strict=True):
                    outcomes[index] = answer
        return [outcome or BatchResult() for outcome in outcomes]

    def _read_one(self, parts: Sequence[str]) -> dict:
        """One path's read, its checks as the single read's but its calls in order."""
        target = self._scope_root + "/" + "/".join(parts)
        raw = self._store._try_download(target)
        if raw is None and self._store._directory_exists(target):
            raise CorruptData("Expected a space file, found a directory") from None
        if raw is None:
            raise NotFound("Space file not found") from None
        return _decode_stored_json(raw)

    def _list_one(self, parts: Sequence[str]) -> list[str]:
        """One path's listing: sorted names, or the missing directory's refusal."""
        directory = self._scope_root + "/" + "/".join(parts)
        return sorted(name for name, _, _ in self._store._list_directory(directory))

    def mkdirs(self, path: str) -> None:
        parts = validate_relative_path(path)
        errors = _errors()
        with self._store._hold_path(
            self._scope, parts, query_name="make_space_directories"
        ) as held:
            if not held:
                raise self._store._busy()
            if self._user_key is not None:
                # A deleted scope is reborn here, its tombstone cleared.
                self._store._delete_file(self._store._join(_USERS_DIR, self._user_key, _TOMBSTONE))
            else:
                self._require_alive()
            try:
                # One call creates the deepest directory and with it every missing
                # ancestor; the locks above keep a deletion from removing them again.
                self._store._client.files.create_directory(
                    self._scope_root + "/" + "/".join(parts)
                )
            except (errors.BadRequest, errors.AlreadyExists, errors.ResourceConflict):
                raise InvalidInput("A space file is in the way of that directory") from None

    def delete_tree(self, path: str) -> None:
        parts = validate_relative_path(path)
        with self._store._hold_exclusive_path(
            self._scope, parts, query_name="delete_space_tree"
        ) as held:
            if not held:
                raise self._store._busy()
            if not self._scope_alive():
                return  # The scope is gone; nothing of it is left to delete.
            target = self._scope_root + "/" + "/".join(parts)
            if not self._store._directory_exists(target):
                # A file, or nothing to delete.
                self._store._delete_file(target)
                return
            # No rename exists, so the subtree is removed here, bottom-up, under
            # the exclusive lock: a deferred drain could not tell a re-created file
            # at the same path from one of the old ones. Sequential, one call per
            # file, holding the lock's session alive between batches — a slow,
            # bounded-only-by-patience removal that this interim store accepts.
            self._store._drain_subtree(
                target,
                1 << 62,
                1 << 62,
                sequential=True,
                keepalive=self._store._current_lease(),
            )
