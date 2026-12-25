"""Unity Catalog volume implementation of :class:`~omnigent.stores.space_store.SpaceStore`.

The interim store for a server deployed as a Databricks App, which runs on
Lakebase and a UC volume and has no shared file system for the local store.
A database-backed store may replace it; until then this one serves Spaces
there with no schema change. Its responsibility is correct storage and
bounded per-request work; read speed comes from the owner-side cache that
sits above it. The deployment README describes its coordination and costs.

## Layout

    spaces/<id>/space.json        # metadata; deleting it deletes the space
    spaces/<id>/files/...         # the space's SpaceFiles scope
    spaces/<id>/.p/<path>/.ptr/<n> # generation markers; the highest is live
    owners/<owner key>/head.json   # the owner's first and newest marker segments
    owners/<owner key>/sNNNNNNNN/<id>  # empty marker: which spaces a user owns
    users/<user key>/...          # one user's SpaceFiles scope
    users/.p/<key>/.ptr/<n>       # that scope root's generation markers
    users/.p/<key>/<path>/.ptr/<n> # generation markers inside the scope
    .trash/<note id>               # cleanup note of a doomed physical directory
    .trash-kept/<note id>          # a rejected note, moved aside, bytes intact

## Invariants

The Files API has no rename, so a deletion hides a tree instead of moving
it: ``delete_tree`` creates the directory's next generation marker, and
the live directory is then ``<name>.g<generation>``. That create-only
upload is the atomic commit. Every operation resolves the covering
pointers first, so the old tree answers ``NotFound`` at once and drains
later in bounded steps recorded in ``.trash/``. A re-created path goes to a fresh generation, so
cleanup never addresses a live file, and a note is validated against the
deletion's own commit record and scope before anything it names is removed.

Reads take no advisory locks; the pointer consult is their atomicity.
Writers hold their path's locks shared and deletions exclusive, in
Postgres transaction-scoped advisory locks. Those locks are no fence, so
a pointer is a folder of create-only markers whose highest is live: a
deletion whose session dropped can never roll a generation back. Pointer files and generation
directories are store-internal: a logical segment named ``.p`` or ``.ptr``,
or ending ``.g<digits>``, is refused.

The layout, the pointer and note formats, and the lock-key derivation are a
cross-version protocol: they must not change while older and newer servers
share a deployment, and every instance serving one volume root must use the
same database, because advisory locks are per database.
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import io
import json
import logging
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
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
    MAX_FILE_BYTES,
    MAX_OWNED_PAGE_SIZE,
    SPACE_ID_PATTERN,
    BatchResult,
    Busy,
    CapacityExceeded,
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
    request_cleanup_state,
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
# A directory at a generation, <name>.g<generation>; ASCII digits only.
_GENERATION_SUFFIX = re.compile(r"\.g([0-9]+)$")
_POINTER_VALUE = re.compile(r"[0-9]+")
_USER_KEY = re.compile(r"[0-9a-f]{32}")
_SPACE_FILES_SCOPE = re.compile(r"spaces/([^/]+)/files")
_USER_SCOPE = re.compile(r"users/([^/]+)")


def _canonical_path(path: str) -> bool:
    """A path whose every component is a real name: none empty, ``.`` or ``..``.

    The transport normalizes those components away, so a path that carries
    one can address content outside the tree its text seems to name. The one
    leading slash of an absolute volume path is not a component.
    """
    body = path[1:] if path.startswith("/") else path
    return all(part not in ("", ".", "..") for part in body.split("/"))


def _plan_well_formed(plan: dict) -> bool:
    """Whether a cleanup note's fields have the types its writers give them.

    Checked before any field is used, so a note of the wrong shape is kept
    aside instead of failing the step partway through it.
    """

    def text(name: str) -> bool:
        return isinstance(plan.get(name), str)

    def number(value: object) -> bool:
        return value is None or (isinstance(value, int) and not isinstance(value, bool))

    def strings(name: str) -> bool:
        value = plan.get(name)
        return value is None or (
            isinstance(value, list) and all(isinstance(item, str) for item in value)
        )

    kind = plan.get("kind")
    if not text("doomed") or not strings("frontier") or not number(plan.get("generation")):
        return False
    if kind == "space":
        return _valid_space_id(plan.get("space_id"))
    if kind == "user":
        return _valid_user_key(plan.get("key"))
    if kind == "dir":
        resolved = plan.get("resolved")
        return (
            _valid_note_scope(plan.get("scope"))
            and _valid_logical_parts(plan.get("parts"))
            and number(plan.get("root"))
            and (resolved is None or (isinstance(resolved, list) and all(map(number, resolved))))
        )
    return False


def _valid_user_key(value: object) -> bool:
    """A user scope's directory key, as :func:`_user_key` makes it."""
    return isinstance(value, str) and _USER_KEY.fullmatch(value) is not None


def _valid_note_scope(value: object) -> bool:
    """A files scope a deletion runs in: a space's files or a user's scope."""
    if not isinstance(value, str):
        return False
    space = _SPACE_FILES_SCOPE.fullmatch(value)
    if space is not None:
        return _valid_space_id(space.group(1))
    user = _USER_SCOPE.fullmatch(value)
    return user is not None and _valid_user_key(user.group(1))


def _valid_logical_parts(value: object) -> bool:
    """Logical path segments a store operation would accept, none reserved."""
    if not isinstance(value, list) or not value:
        return False
    if not all(isinstance(part, str) and "/" not in part for part in value):
        return False
    try:
        return list(_validate_segments("/".join(value))) == value
    except InvalidInput:
        return False


def _with_ancestors(stack: Sequence[str], root: str) -> list[str]:
    """*stack* with every entry's ancestors from *root* placed before it.

    A full saved frontier already holds them; a frontier cut to its deepest
    entry gets its chain back, so the walk revisits each ancestor.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for entry in stack:
        chain = []
        path = entry
        while path.startswith(f"{root}/"):
            chain.append(path)
            path = path.rsplit("/", 1)[0]
        for step in (root, *reversed(chain)):
            if step not in seen:
                seen.add(step)
                ordered.append(step)
    return ordered


def _assert_canonical(path: str) -> None:
    """Refuse a listing or delete path a component can lead out of its tree."""
    if not _canonical_path(path):
        raise InvalidInput("A space path carries an empty, '.' or '..' component")


def _marker_generation(names: Sequence[str]) -> int | None:
    """The live generation a pointer's markers name: the highest, or ``None``.

    Each marker is a positive decimal number, as the store itself writes.
    Anything else is corruption, so every reader — and the drain's own
    validation — fails closed on it.
    """
    generations = []
    for name in names:
        if not _POINTER_VALUE.fullmatch(name) or int(name) < 1:
            raise CorruptData("A generation pointer is not a positive number")
        generations.append(int(name))
    return max(generations) if generations else None


# How long each lock waits; past it a writer answers busy and exclusive() yields
# False. PostgreSQL's lock_timeout applies per lock, so a request blocked on
# several path locks in turn can wait this long for each.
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
# A marker younger than this is not even considered stale; age only triggers
# the check under the owner lock, it never proves a create stopped.
_MARKER_GRACE_MS = 10_000
# Entries a deferred drain removes per bounded step, and notes it drains.
# An entry is a file or an emptied directory; the allowance is exact, a step
# never removes one more.
_DRAIN_REMOVALS_PER_STEP = 64
_DRAIN_NOTES_PER_STEP = 8
# Notes one step may consider, past the busy ones other instances hold.
_DRAIN_NOTE_CANDIDATES = 32
# The largest note the drain writes back: what the reader accepts.
_NOTE_MAX_BYTES = MAX_FILE_BYTES
# Files API calls that settle one rejected note: its download, two validation
# probes and its move aside. The candidate listing always leaves this many.
_NOTE_SETTLE_CALLS = 5
# Drains one instance may hold a note's session at once: each also opens a
# second short session to validate the note, so this many keep at most
# 2 x this many pool connections tied up in cleanup, never the whole pool.
_DRAIN_CONCURRENCY = 4
# Limit each cleanup step to its Files API call budget, reserving one call
# to persist progress. Piggyback cleanup uses the smaller budget below.
_DRAIN_READS_PER_STEP = 160
# One listing may materialize at most this many entries however large the
# directory: generic paging costs the directory's size up to this bound and
# answers CapacityExceeded beyond it, so no request scans without end.
_LISTING_HARD_MAX = 50_000
# The Files API serves at most 1,000 entries per page, so this is the widest
# one page request can be.
_LISTING_PAGE_MAX = 1000
_DRAIN_LISTING_PAGE = 128
# The piggybacked step's per-request budget: one cleanup runs per request,
# after its outermost committed write, making at most this many Files API
# invocations of every kind and removing at most these entries.
_DRAIN_PIGGYBACK_REMOVALS = 10
_DRAIN_PIGGYBACK_READS = 22
_DRAIN_PIGGYBACK_NOTES = 2
# Concurrent Files API calls inside one read or drain wave.
_WAVE_CONCURRENCY = 8

_LOCK_NS = "lock"
_PATH_NS = "path"
_TRASH_DIR = ".trash"
# Rejected cleanup notes, moved out of the queue so they never fill it.
_KEPT_DIR = ".trash-kept"
_SPACES_DIR = "spaces"
_USERS_DIR = "users"
_OWNERS_DIR = "owners"
_FILES_DIR = "files"
_METADATA_FILE = "space.json"
_HEAD_FILE = "head.json"
# The scope-root directory holding generation pointers, mirrored by logical path.
_POINTER_TREE = ".p"
# The pointer file inside a directory's slot of the mirror tree. It is a
# reserved name, so no accepted child directory can take an ancestor's slot.
_POINTER_LEAF = ".ptr"

_T = TypeVar("_T")


def _lock_material(root: str, namespace: str, scope: str, name: str) -> str:
    # The root keeps two stores on different volumes from sharing a lock.
    return f"{root}\n{namespace}\n{scope}\n{name}"


def _valid_space_id(value: object) -> bool:
    return isinstance(value, str) and _SPACE_ID.fullmatch(value) is not None


def _files_models():
    """The SDK's files models, imported only when a listing runs."""
    from databricks.sdk.service import files

    return files


def _errors():
    """The SDK's platform error classes, imported lazily like the artifact store."""
    from databricks.sdk.errors import platform

    return platform


def _reserved_segment(segment: str) -> bool:
    """Whether a logical name collides with the store's internal encoding."""
    return (
        segment in (_POINTER_TREE, _POINTER_LEAF) or _GENERATION_SUFFIX.search(segment) is not None
    )


def _validate_segments(path: str) -> tuple[str, ...]:
    """The path's segments, refusing names the internal layout reserves."""
    segments = validate_relative_path(path)
    if any(_reserved_segment(part) for part in segments):
        raise InvalidInput("Space file path uses a reserved name")
    return segments


class _AdvisoryLease:
    """One open lock session: take locks, close to release them all."""

    def __init__(self, session_cm: contextlib.AbstractContextManager, session: Session) -> None:
        self._session_cm = session_cm
        self._session = session
        self._scopes = 0

    def open_scope(self) -> str:
        """Open a savepoint whose rollback releases the locks taken after it."""
        from sqlalchemy import text

        self._scopes += 1
        name = f"omnigent_scope_{self._scopes}"
        self._session.execute(text(f"SAVEPOINT {name}"))
        return name

    def close_scope(self, name: str) -> None:
        """Release the locks taken since *name* opened; earlier ones stay held.

        A failure here leaves them held until the lease closes, which is safe.
        """
        from sqlalchemy import text

        with contextlib.suppress(DBAPIError):
            self._session.execute(text(f"ROLLBACK TO SAVEPOINT {name}"))
            self._session.execute(text(f"RELEASE SAVEPOINT {name}"))

    def acquire(
        self,
        requests: Sequence[tuple[str, bool]],
        *,
        timeout_s: float,
        savepoint: str | None = None,
    ) -> bool:
        """Take each (key, exclusive) lock; whether all were held.

        A zero timeout tries without waiting: Postgres's ``lock_timeout=0``
        disables the timeout rather than skipping the wait, so that case uses
        the ``pg_try_`` variants and their Boolean results.

        A timed-out statement aborts the whole transaction, which would
        release the session's earlier locks at once, so inside an open
        *savepoint* a failure rolls back to it: every lock taken before it
        stays held and the session stays usable.
        """
        from sqlalchemy import text

        if timeout_s <= 0:
            try:
                for key, exclusive in requests:
                    function = (
                        "pg_try_advisory_xact_lock"
                        if exclusive
                        else "pg_try_advisory_xact_lock_shared"
                    )
                    held = self._session.execute(
                        text(f"SELECT {function}(:key)"),
                        {"key": AdvisoryLocks.lock_number(key)},
                    ).scalar_one()
                    if not held:
                        return False
            except DBAPIError as error:
                if getattr(getattr(error, "orig", None), "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                    return False
                raise
            return True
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
            if savepoint is not None:
                with contextlib.suppress(DBAPIError):
                    self._session.execute(text(f"ROLLBACK TO SAVEPOINT {savepoint}"))
            if getattr(getattr(error, "orig", None), "sqlstate", None) == _LOCK_NOT_AVAILABLE:
                return False
            raise
        return True

    def close(self) -> None:
        self._session_cm.__exit__(None, None, None)


class AdvisoryLocks:
    """Transaction-scoped Postgres advisory locks behind the store's coordination.

    A lease is one managed session: every lock the store takes on a thread
    lands in that thread's open lease. A nested block's locks release when it
    ends, by rolling back its savepoint, and the outermost block's when the
    session closes, whichever way it closes. Session-level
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


class _BudgetSpent(Exception):
    """A drain step's call allowance is exhausted."""


class _CallBudget:
    """A drain step's Files API invocation budget, thread-safe."""

    def __init__(self, limit: int) -> None:
        self._lock = threading.Lock()
        self.left = limit

    def spend(self, count: int = 1) -> None:
        with self._lock:
            if self.left < count:
                raise _BudgetSpent()
            self.left -= count

    def refund(self, count: int = 1) -> None:
        """Give a reserved call back, for the write that reserved it."""
        with self._lock:
            self.left += count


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
        :param maintain: Whether committed writes and deletions run the bounded
            drain of doomed directories, read live each time: a bool, or a
            callable such as the spaces feature flag.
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
        # Nonblocking admission for drains, so cleanup never holds every
        # pool connection waiting for one more of its own.
        self._drain_admission = threading.Semaphore(_DRAIN_CONCURRENCY)
        # This thread's open lease and the lock keys it holds, with how deeply.
        self._held = threading.local()
        # This thread's nesting of exclusive scopes: the piggybacked cleanup
        # runs once per request, after the outermost successful one.
        self._cleanup_depth = threading.local()
        # This thread's active drain call budget, if a step is running.
        self._drain_budget = threading.local()
        # A lock engine this store built from ``db_uri`` is its own to dispose.
        self._owns_engine = engine is None

    def close(self) -> None:
        """Stop the read-wave threads and dispose the lock engine the store built.

        Blocking: it joins the threads and closes the pool's connections, so
        call it off any event loop. An engine or lock coordinator the caller
        passed in stays the caller's.
        """
        with self._executor_lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        with self._bind_lock:
            engine = self._engine if self._owns_engine else None
            if engine is not None:
                self._engine = None
                self._coordinator = None
        if engine is not None:
            engine.dispose()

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
        # blocks hold, each [depth, exclusive].
        state = getattr(self._held, "state", None)
        if state is None:
            state = {"lease": None, "keys": {}}
            self._held.state = state
        return state  # type: ignore[no-any-return]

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
        connection per thread however deep the nesting. An inner hold takes
        its own locks inside a savepoint it rolls back when its block ends, so
        every lock lasts as long as its own block. A key a live block holds
        covers a shared request, or any request when held exclusively. A
        shared hold never covers an exclusive one: the upgrade is refused as
        busy, because acquiring it would have to exclude this very hold, and
        two upgraders would deadlock waiting on each other.
        """
        wait_s = _LOCK_WAIT_S if timeout_s is None else timeout_s
        state = self._lock_state()
        keys: dict[str, list] = state["keys"]  # type: ignore[assignment]
        covered: list[str] = []
        fresh: list[tuple[str, bool]] = []
        refused = False
        for key, exclusive in requests:
            live = keys.get(key)
            if live is None:
                fresh.append((key, exclusive))
            elif live[1] or not exclusive:
                covered.append(key)
            else:
                refused = True
        if refused:
            yield False
            return
        for key in covered:
            keys[key][0] += 1
        if not fresh:
            try:
                yield True
            finally:
                self._release_covered(keys, covered)
            return
        lease: _AdvisoryLease | None = state["lease"]  # type: ignore[assignment]
        owns_lease = lease is None
        scope: str | None = None
        try:
            if lease is None:
                lease = self._lock_source().open_lease(query_name)
                state["lease"] = lease
            else:
                scope = lease.open_scope()
            got = lease.acquire(fresh, timeout_s=wait_s, savepoint=scope)
        except Exception as error:
            self._release_covered(keys, covered)
            self._end_hold(state, lease, owns_lease, scope)
            if isinstance(error, StoreError):
                raise
            # A broken database (credentials, connection, pool) must not read as contention.
            _LOG.warning("A space lock acquisition failed; answering busy", exc_info=True)
            raise Busy("The space locks are busy; try again") from error
        if not got:
            self._release_covered(keys, covered)
            self._end_hold(state, lease, owns_lease, scope)
            yield False
            return
        for key, exclusive in fresh:
            keys[key] = [1, exclusive]
        try:
            yield True
        finally:
            for key, _ in fresh:
                keys.pop(key, None)
            self._release_covered(keys, covered)
            self._end_hold(state, lease, owns_lease, scope)

    @staticmethod
    def _release_covered(keys: dict[str, list], covered: Sequence[str]) -> None:
        for key in covered:
            entry = keys.get(key)
            if entry is not None:
                entry[0] -= 1

    def _end_hold(
        self, state: dict[str, object], lease: object, owns_lease: bool, scope: str | None
    ) -> None:
        """Release what one hold took: its whole lease if it opened one, else its scope."""
        if owns_lease:
            self._close_owned_lease(state, lease)
        elif scope is not None and lease is not None:
            lease.close_scope(scope)  # type: ignore[attr-defined]

    def _close_owned_lease(
        self, state: dict[str, object], lease: object = None, owns_lease: bool = True
    ) -> None:
        if not owns_lease:
            return
        state["lease"] = None
        if lease is not None:
            try:
                lease.close()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - the work already ran; report it
                # A session lost mid-operation released its locks early, which
                # advisory locks cannot fence, so the store says so.
                _LOG.warning("A space lock session failed to close cleanly", exc_info=True)

    @contextlib.contextmanager
    def _name_lock(
        self, scope: str, name: str, *, query_name: str, timeout_s: float | None = None
    ) -> Iterator[bool]:
        """An ``exclusive(name)`` lock, in the namespace apart from path locks."""
        key = _lock_material(self._root, _LOCK_NS, scope, name)
        with self._hold([(key, True)], query_name=query_name, timeout_s=timeout_s) as held:
            yield held

    @contextlib.contextmanager
    def _hold_shared_chain(
        self, scope: str, segments: Sequence[str], *, query_name: str
    ) -> Iterator[bool]:
        """A writer's locks: shared on the scope root and each ancestor directory."""
        keys = [_lock_material(self._root, _PATH_NS, scope, "")]
        walked = ""
        for part in segments:
            walked = f"{walked}/{part}" if walked else part
            keys.append(_lock_material(self._root, _PATH_NS, scope, walked))
        with self._hold([(key, False) for key in keys], query_name=query_name) as held:
            yield held

    @contextlib.contextmanager
    def _hold_exclusive_dir(
        self, scope: str, segments: Sequence[str], *, query_name: str
    ) -> Iterator[bool]:
        """A deletion's lock: exclusive on the deleted directory alone.

        Readers hold nothing (the generation pointer is their atomicity), so
        this excludes only the writers that hold the directory shared.
        """
        walked = "/".join(segments)
        key = _lock_material(self._root, _PATH_NS, scope, walked)
        with self._hold([(key, True)], query_name=query_name) as held:
            yield held

    @staticmethod
    def _busy() -> Busy:
        return Busy()

    # ── Files API plumbing ──────────────────────────────────

    def _join(self, *parts: str) -> str:
        return "/".join((self._root, *parts))

    def _download(self, path: str) -> bytes:
        response = self._try_download(path)
        if response is None:
            raise NotFound("Space file not found") from None
        return response

    def _budget_left(self) -> float:
        """Calls left in this thread's active drain budget, unbounded."""
        budget = getattr(self._drain_budget, "state", None)
        return budget.left if budget is not None else float("inf")

    def _spend_calls(self, count: int = 1) -> None:
        budget = getattr(self._drain_budget, "state", None)
        if budget is not None:
            budget.spend(count)

    def _try_download(self, path: str) -> bytes | None:
        self._spend_calls()
        errors = _errors()
        try:
            response = self._client.files.download(path)
        except errors.NotFound:
            return None
        contents = response.contents
        if contents is None:
            return b""
        try:
            # One byte past the limit is enough for every decoder to refuse an
            # oversized file without the store holding its whole body.
            return contents.read(MAX_FILE_BYTES + 1)
        finally:
            with contextlib.suppress(Exception):
                contents.close()

    def _upload(self, path: str, data: bytes, *, overwrite: bool = False) -> None:
        """Upload *data*, treating a failure that still stored these bytes as success.

        The SDK can store the file and fail the call anyway: its logger can
        raise, a lost response can time out, and its own retry of a create-only
        upload can meet the first attempt's file. Reading back settles each,
        on the logger failure's one retry as on the first attempt.
        """
        for attempt in range(2):
            self._spend_calls()
            try:
                self._client.files.upload(path, io.BytesIO(data), overwrite=overwrite)
                return
            except TypeError:
                if attempt == 0:
                    continue  # The SDK logger failed; retry once.
                if self._try_download(path) == data:
                    return
                raise
            except Exception:  # Re-raised unless the bytes landed.
                if self._try_download(path) == data:
                    return
                raise

    def _upload_create_only(self, path: str, data: bytes) -> bool:
        """Upload create-only; ``False`` when the path already holds anything.

        Existence is established before the upload, under the path's lock: a
        file that was there before this attempt is never this attempt's,
        whatever its bytes, so only an initially absent path can be settled
        as this upload's own success after the SDK fails reporting it — a
        logger failure, a lost response, or its retry meeting this write.
        """
        errors = _errors()
        if self._file_exists(path):
            return False
        for attempt in range(2):
            self._spend_calls()
            try:
                self._client.files.upload(path, io.BytesIO(data), overwrite=False)
                return True
            except errors.ResourceConflict:
                return False  # A directory is at the path; the server rejects it.
            except errors.AlreadyExists:
                # Absent a moment ago: these bytes are this attempt's own retry.
                return self._try_download(path) == data
            except TypeError:
                # The store may have persisted the file before the logger raised.
                if self._try_download(path) == data:
                    return True
                if self._file_exists(path) or self._directory_exists(path):
                    return False
                if attempt == 0:
                    continue  # Nothing landed; retry once.
                raise
            except Exception:  # Re-raised unless the bytes landed.
                if self._try_download(path) == data:
                    return True
                raise
        return False

    def _delete_file(self, path: str) -> None:
        """Remove one file, tolerating its absence."""
        _assert_canonical(path)
        self._spend_calls()
        errors = _errors()
        with contextlib.suppress(errors.NotFound):
            self._client.files.delete(path)

    def _delete_directory(self, path: str) -> bool:
        """Remove an empty directory; ``False`` when it still holds entries.

        The call is spent whether it succeeds or not — the attempt is the
        cost — so a drain step's budget counts failed removals too.
        """
        _assert_canonical(path)
        self._spend_calls()
        errors = _errors()
        try:
            self._client.files.delete_directory(path)
        except (errors.BadRequest, errors.AlreadyExists):
            return False
        except errors.NotFound:
            return True
        return True

    def _directory_exists(self, path: str) -> bool:
        self._spend_calls()
        errors = _errors()
        try:
            self._client.files.get_directory_metadata(path)
        except errors.NotFound:
            return False
        return True

    def _file_exists(self, path: str) -> bool:
        self._spend_calls()
        errors = _errors()
        try:
            self._client.files.get_metadata(path)
        except errors.NotFound:
            return False
        return True

    def _list_page(
        self, path: str, page_token: str | None, page_size: int
    ) -> tuple[list, str | None]:
        """One page of a directory listing, as its own SDK request — the same
        request the SDK's own auto-paginating iterator would make, made here
        so every page is a charged call."""
        _assert_canonical(path)
        query: dict[str, object] = {"page_size": page_size}
        if page_token is not None:
            query["page_token"] = page_token
        headers = {"Accept": "application/json"}
        workspace_id = getattr(getattr(self._client, "config", None), "workspace_id", None)
        if workspace_id:
            headers["X-Databricks-Workspace-Id"] = workspace_id
        page = self._client.api_client.do(
            "GET",
            f"/api/2.0/fs/directories{urllib.parse.quote(path)}",
            query=query,
            headers=headers,
        )
        assert isinstance(page, dict)  # The directories endpoint answers JSON.
        contents = [
            _files_models().DirectoryEntry.from_dict(item) for item in page.get("contents") or []
        ]
        return contents, page.get("next_page_token") or None

    def _list_directory(
        self, path: str, *, bound: int | None = None
    ) -> list[tuple[str, bool, int | None]]:
        """A directory's (name, is_directory, last_modified) entries.

        The Files API lists files before directories and not by name, so callers
        sort what they need. *bound* caps how many entries the listing returns;
        without one, the hard maximum applies and a larger directory answers
        ``CapacityExceeded`` rather than scanning without end. The listing is
        paged here, one request per page, so every page spends one of the call
        budget; retries the SDK itself makes inside one request are its own,
        bounded by its retry timeout, and are not counted.
        """
        cap = _LISTING_HARD_MAX if bound is None else bound
        page_size = min(cap, _LISTING_PAGE_MAX)
        entries: list = []
        page_token: str | None = None
        errors = _errors()
        try:
            while True:
                self._spend_calls()  # Every page is a request of its own.
                page, page_token = self._list_page(path, page_token, page_size)
                entries.extend(page)
                if page_token is None or len(entries) >= cap:
                    break
        except errors.NotFound:
            raise NotFound("Space directory not found") from None
        if bound is None and page_token is not None and len(entries) >= _LISTING_HARD_MAX:
            raise CapacityExceeded("A space directory holds too much to list")
        return [
            (entry.name or "", bool(entry.is_directory), entry.last_modified) for entry in entries
        ]

    def _together(self, calls: Sequence[Callable[[], _T]]) -> list[_T]:
        """Run independent reads at once; the first failure stops the batch.

        Called from inside one of this store's own pool workers, the calls run
        inline instead — a batch task's own probe wave must not queue behind
        the tasks filling the pool.
        """
        if not calls:
            return []
        if len(calls) == 1 or getattr(self._pool_depth, "depth", 0) > 0:
            return [call() for call in calls]
        if self._executor is None:
            with self._executor_lock:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=_WAVE_CONCURRENCY, thread_name_prefix="space-store"
                    )
        budget = getattr(self._drain_budget, "state", None)
        futures = [self._executor.submit(self._pooled, call, budget) for call in calls]
        try:
            return [future.result() for future in futures]
        finally:
            for future in futures:
                future.cancel()

    _pool_depth = threading.local()

    def _pooled(self, call: Callable[[], _T], budget: _CallBudget | None = None) -> _T:
        # A wave member spends from the caller thread's budget: threading
        # locals do not cross threads, so the caller passes it in.
        if budget is not None:
            self._drain_budget.state = budget
        depth = getattr(self._pool_depth, "depth", 0)
        self._pool_depth.depth = depth + 1
        try:
            return call()
        finally:
            self._pool_depth.depth = depth
            if budget is not None:
                self._drain_budget.state = None

    def _run(self, calls: Sequence[Callable[[], None]]) -> None:
        """Run independent calls concurrently; the first failure stops the batch."""
        self._together(calls)

    def _pointer_root(self, scope: str, user_key: str | None) -> str:
        """The fixed directory holding one scope's generation pointers.

        Beside the content, never inside it: ``users/.p/<key>`` for a user
        scope, ``spaces/<id>/.p`` for a space. A scope's deletions never doom
        its own pointer tree, and a directory's pointer slot (``<path>/.ptr``)
        never collides with a child directory's slot.
        """
        if user_key is not None:
            return self._join(_USERS_DIR, _POINTER_TREE, user_key)
        return self._join(scope.rsplit("/", 1)[0], _POINTER_TREE)

    def _pointer_path(self, pointer_root: str, parts: Sequence[str]) -> str:
        """The pointer file for a logical directory, in its scope's mirror tree."""
        slot = "/".join(parts)
        leaf = f"{slot}/{_POINTER_LEAF}" if slot else _POINTER_LEAF
        return f"{pointer_root}/{leaf}"

    @contextlib.contextmanager
    def _hold_fresh(
        self,
        requests: Sequence[tuple[str, bool]],
        *,
        query_name: str,
        timeout_s: float | None = None,
    ) -> Iterator[bool]:
        """Hold the locks in their own short session, apart from this thread's open one.

        The drain validates a note under the deletion's lock but must not hold
        it while it removes the doomed tree, so this runs the check in a
        separate lease that closes — releasing the deletion's lock — before
        the removal begins.
        """
        state = self._lock_state()
        saved = (state["lease"], state["keys"])
        state["lease"], state["keys"] = None, {}
        try:
            with self._hold(requests, query_name=query_name, timeout_s=timeout_s) as held:
                yield held
        finally:
            state["lease"], state["keys"] = saved  # type: ignore[assignment]

    def _probe_pointers(
        self, paths: dict[str, str], *, liveness: str | None = None
    ) -> tuple[dict[str, int | None], bool]:
        """Pointer files by logical key: the generation each names, absent as ``None``.

        One listing wave — a pointer is its folder of generation markers,
        read once, absent when the folder is — and the scope's liveness file
        rides the same wave. All calls are independent, so probes for a whole
        path or a batch window run together.
        """
        if not paths and liveness is None:
            return {}, True
        generations: dict[str, int | None] = dict.fromkeys(paths, None)
        alive: list[bool] = []
        calls: list[Callable[[], None]] = []

        def read(logical: str) -> None:
            generations[logical] = self._read_generation(paths[logical])

        calls.extend(lambda logical=logical: read(logical) for logical in paths)
        if liveness is not None:
            calls.append(lambda: alive.append(self._file_exists(liveness)))
        self._together(calls)
        if liveness is not None and not alive[0]:
            raise NotFound("Space not found")
        return generations, (alive[0] if liveness is not None else True)

    # ── SpaceFiles ──────────────────────────────────────────

    def _files(self, scope: str, *, create_root: bool, user_key: str | None = None) -> SpaceFiles:
        return _VolumeSpaceFiles(
            self,
            scope,
            create_root=create_root,
            user_key=user_key,
            pointer_root=self._pointer_root(scope, user_key),
        )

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
        # The lock covers the whole publication, so a stale-marker reclaim
        # never interleaves with a live create; the marker goes first, so a
        # stopped create leaves a marker the next owner page repairs.
        with self._owner_index(owner_dir, query_name="create_space"):
            segment = self._segment_with_room(owner_dir)
            marker = self._join(owner_dir, segment, space.id)
            if not self._upload_create_only(marker, b""):
                raise Conflict("A space with this ID already exists", reason="already_exists")
            metadata = self._join(_SPACES_DIR, space.id, _METADATA_FILE)
            try:
                self._client.files.create_directory(self._join(_SPACES_DIR, space.id, _FILES_DIR))
                self._upload(metadata, _encode(_space_metadata(space, segment)))
            except BaseException:
                # The half-made space was never handed to anyone. An upload that
                # failed may still have stored the metadata, so the marker goes
                # only once the metadata is confirmed gone: a live space always
                # keeps the marker its owner's pages list it by.
                with contextlib.suppress(Exception):
                    self._delete_file(metadata)
                    if not self._file_exists(metadata):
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
        with self._hold_shared_chain(scope, (), query_name="rename_space") as held:
            if not held:
                raise self._busy()
            found = self._read_record(space_id)
            if found is None:
                return None
            current, segment = found
            if current.name == name:
                return current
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
        with self._hold_exclusive_dir(scope, (), query_name="delete_space") as held:
            if not held:
                raise self._busy()
            found = self._read_record(space_id)
            if found is None:
                return False
            space, segment = found
            # The note first, inside the lock: anything failing from here
            # leaves the space standing, and the drain — checking the
            # metadata under this lock — drops the note. The delete commits.
            self._note_trash(
                {
                    "kind": "space",
                    "space_id": space.id,
                    "doomed": self._join(_SPACES_DIR, space.id),
                }
            )
            self._delete_file(self._join(_SPACES_DIR, space.id, _METADATA_FILE))
        owner_dir = self._owner_dir(space.owner_id, space.owner_registration)
        self._delete_file(self._join(owner_dir, segment, space_id))
        # The delete has committed: a busy owner index only puts off retiring
        # the emptied segment, which a later delete or page does.
        with contextlib.suppress(Busy, Conflict, NotFound):
            if not self._list_directory(self._join(owner_dir, segment)):
                self._drop_empty_segment(owner_dir, segment)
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
        scope = f"{_USERS_DIR}/{user_key}"
        pointer = self._pointer_path(self._pointer_root(scope, user_key), ())
        with self._hold_exclusive_dir(scope, (), query_name="delete_user_files") as held:
            if not held:
                raise self._busy()
            # The scope root's own pointer decides which physical root is live;
            # a missing generation means the scope is deleted and not resurrected.
            root = self._probe_pointers({"": pointer})[0][""]
            physical = self._join(scope) if root is None else self._join(f"{scope}.g{root}")
            if root is not None and not self._directory_exists(physical):
                return  # Already deleted, never resurrected.
            # The note (durable intent, naming the doomed physical root and the
            # generation it dooms) goes first; the marker upload commits, and a
            # mkdirs resurrects the scope by materializing the next generation.
            self._note_trash(
                {
                    "kind": "user",
                    "key": user_key,
                    "generation": root or 0,
                    "doomed": physical,
                }
            )
            self._publish_generation(pointer, root)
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
        # Markers can outlive a deletion that stopped half-way; they cost a read
        # but no slot, and are reclaimed under the owner lock once the space's
        # metadata is missing there.
        reads_left = 2 * limit
        # Bounded work per page: at most two segments listed and 2 * limit
        # metadata reads, in waves of `limit` so a page of live spaces costs one
        # per space; a page can come back short or empty and still continue.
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
            elif not markers and number < last:
                # Only an older segment can retire; the newest one holds the
                # next create, and rechecking it under the owner lock would
                # make an empty page wait behind creates for nothing.
                self._drop_empty_segment(owner_dir, segment)
            candidates = markers[:reads_left]
            while candidates and len(owned) < limit and reads_left > 0:
                wave, candidates = candidates[:limit], candidates[limit:]
                records = self._read_many([name for name, _ in wave])
                for name, last_modified in wave:
                    if len(owned) == limit or reads_left == 0:
                        break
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
                    self._reclaim_stale_marker(owner_dir, segment, name, last_modified)
                if len(owned) >= limit or reads_left == 0:
                    break
            # A full page keeps a same-segment cursor while unread markers
            # remain in this segment, so paging never stops a page early.
            if (len(owned) >= limit or reads_left == 0) and last_read:
                if any(name > last_read for name, _ in markers):
                    return owned, f"{segment}/{last_read}"
            if number < last and (len(owned) == limit or reads_left == 0 or number > start_number):
                return owned, f"{self._segment_name(number + 1)}/"
        return owned, None

    def _reclaim_stale_marker(
        self, owner_dir: str, segment: str, space_id: str, last_modified: int | None
    ) -> None:
        """Remove a marker whose space never finished being created.

        Age only triggers the check. Under the owner lock — which a live
        create holds across its whole publication — the space's metadata is
        re-read, and only a marker whose metadata is still missing is removed.
        """
        if last_modified is not None:
            if int(time.time() * 1000) - last_modified <= _MARKER_GRACE_MS:
                return
        try:
            with self._owner_index(owner_dir, query_name="reclaim_owner_marker"):
                if self._read_record(space_id) is not None:
                    return  # A live space: the marker stays.
                self._delete_file(self._join(owner_dir, segment, space_id))
        except Busy:
            # A create is publishing under the lock; its marker is not stale.
            return

    def _clear_retired_slot(self, directory: str) -> None:
        """Clear a retired tree that still occupies a file's physical slot.

        The pointer already hid the tree from every reader, so this is the
        deferred cleanup brought forward. Inside a request it spends that
        request's one cleanup allowance — the step after the write is then
        skipped, and a second retired slot answers busy — so a request never
        makes more than one piggyback-sized step of cleanup calls. A tree too
        big for it answers busy, and the drain's own steps finish it.
        """
        request = request_cleanup_state.get()
        if request is not None:
            if request["drained"]:
                raise Busy("A retired directory is still clearing; try again")
            request["drained"] = True
        self._drain_budget.state = _CallBudget(_DRAIN_PIGGYBACK_READS)
        try:
            _, complete, _ = self._drain_subtree([directory], _DRAIN_PIGGYBACK_REMOVALS)
        finally:
            self._drain_budget.state = None
        if not complete:
            raise Busy("A retired directory is still clearing; try again") from None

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
        if len(raw) > MAX_FILE_BYTES:
            raise CorruptData("Invalid space owner index")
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
                raise Busy("The space owner index is busy; try again")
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

    def _note_trash(self, plan: dict) -> None:
        """Record a note of a deletion's intent: its plan and doomed directory.

        The note must persist before the deletion commits: cleanup discovers
        its work only through notes, and nothing sweeps an orphaned doomed
        tree. A note that fails to record therefore raises, the caller's
        delete fails retryably, and the data stays visible until a retry
        succeeds (see :meth:`_drain_note` for how the drain validates a
        recorded plan before removing anything).
        """
        self._upload_create_only(
            self._join(_TRASH_DIR, uuid.uuid4().hex),
            json.dumps(plan).encode("utf-8"),
        )

    def _drain_piggyback(self) -> None:
        """Run one request-scoped bounded cleanup step after a successful outer
        exclusive scope; skip while disabled or inside an open record scope."""
        state = getattr(self._cleanup_depth, "state", None)
        if state is not None and state["depth"] > 0:
            return  # A record-lock scope is still open; its exit runs it.
        request = request_cleanup_state.get()
        if request is not None:
            if request["drained"]:
                return  # This request's single step has already run.
            request["drained"] = True
        if not self._maintain_flag():
            return
        try:
            self._drain_step(
                budget=_DRAIN_PIGGYBACK_REMOVALS,
                reads=_DRAIN_PIGGYBACK_READS,
                notes=_DRAIN_PIGGYBACK_NOTES,
            )
        except Exception:  # noqa: BLE001 — the step only cleans up; it continues later
            _LOG.warning("A space cleanup step failed; it continues later", exc_info=True)

    def _drain_step(
        self,
        budget: int | None = None,
        *,
        reads: int | None = None,
        notes: int | None = None,
    ) -> int:
        """One bounded step of the deferred drain; how many entries it removed.

        Each note is claimed without waiting (a zero-timeout try), so a note
        another instance holds is skipped, and the step's removal budget is
        shared across the notes it drains, so a wide note cannot starve the
        rest. Every Files API invocation the step makes spends one of its
        call budget — every listing page and every failed attempt included;
        retries the SDK makes inside one request are its own, bounded by
        its retry timeout, and are not counted.
        """
        remaining = _DRAIN_REMOVALS_PER_STEP if budget is None else budget
        note_cap = _DRAIN_NOTES_PER_STEP if notes is None else notes
        limit = _DRAIN_READS_PER_STEP if reads is None else reads
        self._drain_budget.state = _CallBudget(limit)
        removed = drained = 0
        try:
            pages = max(1, int(min(self._budget_left(), 1 << 20)) - _NOTE_SETTLE_CALLS)
            bound = min(_DRAIN_NOTE_CANDIDATES, pages * _LISTING_PAGE_MAX)
            try:
                candidates = self._list_directory(self._join(_TRASH_DIR), bound=bound)
            except (_BudgetSpent, NotFound):
                return 0
            pending = sum(1 for _, is_dir, _ in candidates if not is_dir)
            for note, is_dir, _ in candidates:
                if remaining <= 0 or self._budget_left() <= 0 or drained >= note_cap:
                    break
                if is_dir:
                    continue
                if not self._drain_admission.acquire(blocking=False):
                    break  # This instance drains at most a few notes at once.
                try:
                    with self._name_lock(
                        _TRASH_DIR,
                        f"note/{note}",
                        query_name="drain_trash_note",
                        timeout_s=0,
                    ) as held:
                        if not held:
                            continue  # Another instance is draining this note.
                        share = max(1, remaining // max(1, pending - drained))
                        try:
                            step, _, rejected = self._drain_note(note, share)
                        except _BudgetSpent:
                            break  # The note keeps whatever progress it saved.
                        if rejected:
                            continue  # Moved aside: no note slot spent on it.
                        drained += 1
                        removed += step
                        remaining -= step
                finally:
                    self._drain_admission.release()
            return removed
        finally:
            self._drain_budget.state = None

    def _drain_note(self, note: str, budget: int) -> tuple[int, bool, bool]:
        """Drain one note's doomed directory within *budget*.

        Returns how many entries it removed, whether the note is finished,
        and whether it was rejected — unreadable, or naming content its own
        scope cannot prove, which no later step can change. A rejected note
        moves, bytes intact, out of the queue into the kept folder.

        The plan is validated before anything is removed: the drain takes the
        deletion's own lock — in a short session of its own, without waiting —
        and reads the deletion's commit record. A busy lock means the deletion
        is in flight: the note stays pending. A record that did not move means
        the deletion failed: the note is dropped, with its files untouched.
        Only a committed plan's doomed directory is removed, unlocked — its
        generation is unreachable, so nothing live can be under it.

        The traversal's frontier is written back into the note when a step
        ends with work left, so the next step resumes inside the tree
        instead of re-listing the same wide root from the top: a root whose
        children alone exceed the read budget still makes progress.
        """
        note_path = self._join(_TRASH_DIR, note)
        try:
            raw = self._download(note_path)
        except NotFound:
            return 0, True, False
        try:
            plan = _decode_stored_json(raw)
        except CorruptData:
            plan = None
        if plan is None or not _plan_well_formed(plan):
            _LOG.warning("A cleanup note cannot be read; it is kept aside", extra={"note": note})
            self._retain_note(note, raw)
            return 0, False, True
        try:
            committed = self._note_committed(plan)
        except _BudgetSpent:
            return 0, False, False  # Unvalidated: the note stays for the next step.
        except (CorruptData, InvalidInput):
            # A commit record that names no positive generation is
            # corruption, not a busy deletion: the note is kept aside.
            _LOG.warning("A cleanup note's commit record is corrupt; it is kept aside")
            self._retain_note(note, raw)
            return 0, False, True
        if committed is None:
            return 0, False, False  # The deletion is in flight; the note stays.
        if not committed:
            self._delete_file(note_path)
            return 0, True, False
        if not self._note_paths_bound(plan):
            _LOG.warning(
                "A cleanup note names content outside its own scope; it is kept aside",
                extra={"note": note},
            )
            self._retain_note(note, raw)
            return 0, False, True  # Unproven content: nothing under it is touched.
        doomed = plan.get("doomed")
        frontier = plan.get("frontier")
        stack: list[str] = (
            [str(part) for part in frontier] if isinstance(frontier, list) and frontier else []
        )
        if not isinstance(doomed, str):
            stack = []
        elif not stack:
            stack = [doomed]
        else:
            stack = _with_ancestors(stack, doomed)
        started = list(stack)
        # One call of the budget is reserved for the step's last write: the
        # frontier's or the completed note's deletion, so the traversal
        # stops before it would spend it.
        try:
            self._spend_calls()
        except _BudgetSpent:
            return 0, False, False  # Nothing left to walk or save: the note stays.
        removed, complete, remaining = self._drain_subtree(stack, budget)
        active = getattr(self._drain_budget, "state", None)
        if active is not None:
            active.refund()  # The write-back spends the reserved call itself.
        if complete:
            self._delete_file(note_path)
        elif remaining != started:
            # The returned frontier is what the next step resumes from. One too
            # long to read back keeps only its deepest entry: the ancestors are
            # rebuilt on load, and re-listing them finds the dropped siblings.
            plan["frontier"] = remaining
            encoded = json.dumps(plan).encode("utf-8")
            if len(encoded) > _NOTE_MAX_BYTES:
                plan["frontier"] = remaining[-1:]
                encoded = json.dumps(plan).encode("utf-8")
            if len(encoded) <= _NOTE_MAX_BYTES:
                with contextlib.suppress(Exception):  # the next step retries
                    self._upload(note_path, encoded, overwrite=True)
        return removed, complete, False

    def _retain_note(self, note: str, raw: bytes) -> None:
        """Move a rejected note out of the queue into the kept folder, bytes intact.

        A note past the size limit was read only up to it, so its whole body is
        streamed from its download into the copy rather than held in memory.
        """
        source, kept = self._join(_TRASH_DIR, note), self._join(_KEPT_DIR, note)
        with contextlib.suppress(_BudgetSpent):  # A later step moves it instead.
            if len(raw) > MAX_FILE_BYTES:
                self._stream_copy(source, kept)
            else:
                self._upload(kept, raw, overwrite=True)
            self._delete_file(source)

    def _stream_copy(self, source: str, target: str) -> None:
        """Copy *source* to *target* through a spooled file: memory up to the
        size limit, disk past it, and seekable, so every SDK upload path —
        the plain one asks the body for its position — can send it."""
        self._spend_calls(2)
        contents = self._client.files.download(source).contents
        with tempfile.SpooledTemporaryFile(max_size=MAX_FILE_BYTES) as spool:
            if contents is not None:
                try:
                    shutil.copyfileobj(contents, spool, 1024 * 1024)
                finally:
                    with contextlib.suppress(Exception):
                        contents.close()
            spool.seek(0)
            self._client.files.upload(target, spool, overwrite=True)  # type: ignore[arg-type]

    def _note_scope_root(self, plan: dict) -> tuple[str | None, list[str] | None]:
        """The plan's own validated scope root and its logical parts.

        A space names its id, a user scope its key, and a directory deletion
        the files scope it ran in — the identity the note's commit record was
        validated against, not a path the note itself chose.
        """
        kind = plan.get("kind")
        parts = plan.get("parts") or []
        if not isinstance(parts, list):
            return None, None
        if not all(isinstance(part, str) and part not in (".", "..") for part in parts):
            return None, None
        if kind == "space":
            space_id = plan.get("space_id")
            if not isinstance(space_id, str) or not space_id or parts:
                return None, None
            return self._join(_SPACES_DIR, space_id), []
        if kind == "user":
            key = plan.get("key")
            if not isinstance(key, str) or not key or parts:
                return None, None
            return self._join(_USERS_DIR, key), []
        if kind == "dir":
            scope = plan.get("scope")
            if not isinstance(scope, str) or not scope or not parts:
                return None, None
            return self._join(scope), parts
        return None, None

    def _doomed_bound(self, plan: dict, scope_root: str, parts: list[str]) -> bool:
        """The doomed root is exactly the shape the note's own recorded
        deletion produced: each logical name in full, each generation the
        resolution used, and the doomed segment at the declared generation —
        never a sibling name, a shifted suffix, or the live generation.

        An older note that carries no recorded generations is retained and
        skipped: its shape cannot be proven, so nothing is acted on.
        """
        doomed = plan.get("doomed")
        if not isinstance(doomed, str) or not doomed.startswith(scope_root):
            return False
        rest = doomed[len(scope_root) :]
        kind = plan.get("kind")
        if kind == "space":
            return rest == ""
        declared = plan.get("generation")
        if not isinstance(declared, int) or declared < 0:
            return False
        if kind == "user":
            # The scope root itself: plain for a never-deleted scope, or its
            # declared generation — which the commit check has already
            # watched the live pointer move past.
            if rest == "":
                return declared == 0
            suffix = _GENERATION_SUFFIX.fullmatch(rest)
            return suffix is not None and int(suffix.group(1)) == declared
        resolved = plan.get("resolved")
        root = plan.get("root")
        if not isinstance(resolved, list) or len(resolved) != len(parts):
            return False  # An old note: its shape cannot be proven, so it stays.
        if root is not None and not (isinstance(root, int) and root >= 1):
            return False
        for value in resolved:
            if value is not None and not (isinstance(value, int) and value >= 1):
                return False
        if (resolved[-1] or 0) != declared:
            return False  # The doomed segment is not the declared generation.
        if root is None:
            if not rest.startswith("/"):
                return False
            base = rest[1:]
        else:
            head, _, tail = rest.partition("/")
            suffix = _GENERATION_SUFFIX.fullmatch(head)
            if suffix is None or int(suffix.group(1)) != root:
                return False
            base = tail
        segments = base.split("/") if base else []
        if len(segments) != len(parts):
            return False
        for segment, part, generation in zip(segments, parts, resolved, strict=True):
            expected = part if generation is None else f"{part}.g{generation}"
            if segment != expected:
                return False
        return True

    def _note_paths_bound(self, plan: dict) -> bool:
        """The doomed root and every frontier path stay inside the note's own
        validated scope, at exactly the recorded names and generations, and
        no component of either can escape after path normalization — a
        shared volume prefix, a sibling name, the live generation, or a
        ``..`` component is not enough."""
        scope_root, parts = self._note_scope_root(plan)
        if scope_root is None or parts is None:
            return False
        doomed = plan.get("doomed")
        if not isinstance(doomed, str) or not _canonical_path(doomed):
            return False
        if not self._doomed_bound(plan, scope_root, parts):
            return False
        doomed_components = doomed.split("/")
        for step in plan.get("frontier") or []:
            if not isinstance(step, str) or not _canonical_path(step):
                return False
            # Component by component, before any Files API call: a path
            # whose components match the doomed tree's, and only continues
            # below it, is inside it.
            if step.split("/")[: len(doomed_components)] != doomed_components:
                return False
        return True

    def _note_committed(self, plan: dict) -> bool | None:
        """Whether a note's deletion committed; ``None`` when it is in flight
        or its commit record is unreadable.

        The check runs under the deletion's own lock, taken without waiting
        in a separate short session, so it never races the deletion it
        describes: an in-flight deletion holds the lock, a failed one has
        released it with its commit record unmoved. Every Files API call the
        check makes spends one of the step's call budget.
        """
        kind = plan.get("kind")
        if kind == "space":
            space_id = plan.get("space_id")
            if not _valid_space_id(space_id):
                return False
            assert isinstance(space_id, str)
            scope = f"{_SPACES_DIR}/{space_id}/{_FILES_DIR}"
            requests = [(_lock_material(self._root, _PATH_NS, scope, ""), True)]
            with self._hold_fresh(requests, query_name="check_space_note", timeout_s=0) as held:
                if not held:
                    return None
                return not self._file_exists(self._join(_SPACES_DIR, space_id, _METADATA_FILE))
        if kind == "dir":
            scope = plan.get("scope")
            parts = tuple(plan.get("parts") or ())
            if not isinstance(scope, str):
                return False
            user_key = scope[len(_USERS_DIR) + 1 :] if scope.startswith(f"{_USERS_DIR}/") else None
            pointer = self._pointer_path(self._pointer_root(scope, user_key), parts)
            key = "/".join(parts)
            requests = [(_lock_material(self._root, _PATH_NS, scope, key), True)]
            with self._hold_fresh(requests, query_name="check_dir_note", timeout_s=0) as held:
                if not held:
                    return None
                return self._pointer_advanced(pointer, plan.get("generation"))
        if kind == "user":
            user_key = plan.get("key")
            if not isinstance(user_key, str):
                return False
            scope = f"{_USERS_DIR}/{user_key}"
            pointer = self._pointer_path(self._pointer_root(scope, user_key), ())
            requests = [(_lock_material(self._root, _PATH_NS, scope, ""), True)]
            with self._hold_fresh(requests, query_name="check_user_note", timeout_s=0) as held:
                if not held:
                    return None
                return self._pointer_advanced(pointer, plan.get("generation"))
        return False  # An unknown plan never removes anything.

    def _pointer_advanced(self, pointer_path: str, doomed_generation: object) -> bool:
        """Whether the pointer moved past the generation a note dooms.

        A marker that names no positive generation raises ``CorruptData``: a
        malformed record proves nothing either way, so the note it belongs
        to is kept aside, and nothing is removed on an unproven record.
        """
        generation = self._read_generation(pointer_path)
        if generation is None:
            return False  # The pointer never moved: the deletion did not commit.
        return generation > (doomed_generation if isinstance(doomed_generation, int) else 0)

    def _read_generation(self, pointer: str) -> int | None:
        """The live generation in *pointer*'s marker folder, or ``None`` without one."""
        try:
            entries = self._list_directory(pointer)
        except NotFound:
            return None
        if any(is_dir for _, is_dir, _ in entries):
            raise CorruptData("A generation pointer is not a positive number")
        return _marker_generation([name for name, _, _ in entries])

    def _publish_generation(self, pointer: str, current: int | None) -> None:
        """Commit a deletion: create generation ``current + 1``'s marker, then
        drop the one below it.

        Markers are create-only and the highest is live, so a writer whose
        lock lapsed can only collide with a newer marker or add a lower one —
        never roll the live generation back.
        """
        generation = (current or 0) + 1
        if not self._upload_create_only(f"{pointer}/{generation}", b""):
            raise Busy("The space files changed during this deletion; try again")
        if current:
            with contextlib.suppress(Exception):  # A lower marker never decides.
                self._delete_file(f"{pointer}/{current}")

    def _drain_subtree(self, stack: list[str], allowance: int) -> tuple[int, bool, list[str]]:
        """Remove a doomed tree's entries, bottom-up, within *allowance*.

        The traversal starts from *stack* — a fresh walk's root, or a note's
        saved frontier — and returns what remains, so a step that runs out
        of budget inside a wide tree leaves the next one positioned there.
        The allowance counts *removed entries* — files and emptied
        directories alike — exactly, never one more. Every Files API
        invocation — a listing, each member of a parallel delete wave, a
        directory removal, failed attempts included — spends one of the
        step's active call budget, and one listing returns at most a page
        of entries, so a step never walks, reads or removes without bound
        however wide the tree. Doomed directories are fenced by their
        generation: no live path can ever be under one, so no lock guards
        this walk.
        """
        removed = 0
        while stack and allowance > 0 and self._budget_left() >= 1:
            top = stack[-1]
            try:
                entries = self._list_directory(top, bound=_DRAIN_LISTING_PAGE)
            except _BudgetSpent:
                break  # The call budget is spent; the frontier resumes here.
            except NotFound:
                stack.pop()
                continue
            directories = [name for name, is_dir, _ in entries if is_dir]
            files = [name for name, is_dir, _ in entries if not is_dir]
            # A wave is capped by both allowances: its members are parallel,
            # but each is an SDK invocation the budget must cover — the
            # pool carries the budget into the wave's worker threads.
            batch = files[: min(allowance, int(self._budget_left()))]
            if batch:
                base = top
                self._run(
                    [
                        lambda name=name, base=base: self._delete_file(f"{base}/{name}")
                        for name in batch
                    ]
                )
                removed += len(batch)
                allowance -= len(batch)
            if directories:
                # Deeper first; this directory is revisited once they are gone.
                stack.extend(f"{top}/{name}" for name in directories)
                continue
            if files[len(batch) :]:
                continue  # The allowance stopped mid-directory; it resumes next step.
            if allowance <= 0 or self._budget_left() < 1:
                continue  # The parent stays: the next step removes it.
            try:
                swept = self._delete_directory(top)
            except _BudgetSpent:
                continue  # The parent stays: the next step removes it.
            if not swept:
                continue  # Entries appeared again; revisit them next step.
            # A removed directory is a removed entry, budgeted like a file.
            removed += 1
            allowance -= 1
            stack.pop()
        return removed, not stack, stack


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
        pointer_root: str | None = None,
    ) -> None:
        """
        :param store: The owning store.
        :param scope: The scope's directory path relative to the store root.
        :param create_root: Create the scope on its first ``mkdirs``, as for a
            user's scope, by materializing its live generation.
        :param user_key: The user's directory key, whose scope root has a pointer.
        :param pointer_root: The scope's fixed pointer-tree directory.
        """
        self._store = store
        self._scope = scope
        self._create_root = create_root
        self._user_key = user_key
        self._pointer_root = (
            pointer_root if pointer_root is not None else store._pointer_root(scope, user_key)
        )

    # ── resolution ─────────────────────────────────────────

    def _scope_alive_now(self, snapshot: dict) -> bool:
        """The scope's liveness, re-checked: a space's metadata, or a user
        scope's still-materialized root."""
        alive = self._alive_path()
        if alive is not None:
            return self._store._file_exists(alive)
        root = self._resolve((), include_self=True, snapshot=snapshot)
        return root is not None and self._store._directory_exists(root[0])

    def _alive_path(self) -> str | None:
        """The scope's liveness marker: a space's metadata, or a user's live root."""
        if self._user_key is not None:
            return None  # A user scope's live root is its resolved generation.
        return self._store._join(self._scope.rsplit("/", 1)[0], _METADATA_FILE)

    def _probe_scope(
        self,
        targets: Sequence[tuple[str, ...]],
        *,
        liveness: str | None = None,
        optimistic: Sequence[Callable[[], object]] = (),
    ) -> tuple[dict[str, int | None], bool, list, bool]:
        """One wave: the pointer-tree sentinel, the scope's liveness, and the
        caller's optimistic calls against the logical path.

        The sentinel is the scope's pointer root: when that directory does
        not exist, no deletion has ever advanced a pointer in the scope, so
        the logical path *is* the physical one — the optimistic results are
        valid and every pointer is absent, without probing each ancestor.
        When it exists, the caller falls back to a full resolution, but the
        optimistic results are still returned so it can reuse them when
        resolution picks the same physical path.

        :returns: ``(snapshot, alive, optimistic results, fast)`` — the
            snapshot is ``{}`` when no pointer tree exists, a full mapping
            when it does; ``alive=False`` means the scope is deleted; *fast*
            marks the optimistic results as valid as read.
        """
        calls: list[Callable[[], object]] = [
            lambda: self._store._directory_exists(self._pointer_root)
        ]
        if liveness is not None:
            calls.append(lambda: self._store._file_exists(liveness))
        else:
            calls.append(lambda: True)
        calls.extend(optimistic)
        wave = self._store._together(calls)
        sentinel, live = wave[0], wave[1]
        if not live:
            return {}, False, [], False
        if not sentinel:
            return {}, True, wave[2:], True
        paths: dict[str, str] = {}
        if self._user_key is not None:
            paths[""] = self._store._pointer_path(self._pointer_root, ())
        for target in targets:
            paths["/".join(target)] = self._store._pointer_path(self._pointer_root, target)
        snapshot, _ = self._store._probe_pointers(paths)
        return snapshot, True, wave[2:], False

    def _resolve(
        self,
        chain: Sequence[str],
        *,
        include_self: bool,
        snapshot: dict[str, int | None] | None = None,
        alive: bool = False,
    ) -> tuple[str, dict[str, int | None]] | None:
        """A directory chain's physical path, with the pointer snapshot.

        :param chain: The path's segments; the last names the target directory
            when *include_self* is set, and the file's parent otherwise.
        :param snapshot: A snapshot :meth:`_probe_scope` already took; taken
            here when omitted.
        :returns: ``(physical directory, pointer snapshot)``, or ``None`` when
            the scope is deleted (a space's metadata is gone, or a user
            scope's live generation is not materialized).
        """
        depth = len(chain) if include_self else max(0, len(chain) - 1)
        if snapshot is None:
            targets = [tuple(chain[: end + 1]) for end in range(depth)]
            snapshot, live, _, _ = self._probe_scope(targets, liveness=self._alive_path())
            if not live:
                return None
        base = self._store._join(self._scope)
        root_generation = snapshot.get("") if self._user_key is not None else None
        if root_generation is not None:
            base = self._store._join(f"{self._scope}.g{root_generation}")
            if alive and not self._store._directory_exists(base):
                return None  # A deleted user scope: not yet resurrected.
        physical = base
        for index, part in enumerate(chain[:depth]):
            generation = snapshot.get("/".join(chain[: index + 1]))
            suffix = f".g{generation}" if generation is not None else ""
            physical = f"{physical}/{part}{suffix}"
        return physical, snapshot

    def _directory(
        self, parts: Sequence[str], *, alive: bool
    ) -> tuple[str, dict[str, int | None]] | None:
        """The physical directory itself, with its snapshot."""
        return self._resolve(parts, include_self=True, alive=alive)

    def _covering(self, parts: Sequence[str], *, include_self: bool) -> list[tuple[str, ...]]:
        """The logical directories whose pointers cover a path."""
        depth = len(parts) if include_self else max(0, len(parts) - 1)
        return [tuple(parts[: end + 1]) for end in range(depth)]

    def _moved(
        self,
        snapshot: dict[str, int | None],
        covering: Sequence[tuple[str, ...]],
        *,
        fast: bool = False,
        liveness: str | None = None,
    ) -> bool:
        """Whether the scope or any covering pointer moved since a read's
        resolution.

        The same fixed pointer paths the resolution used. With *fast*, the
        read ran optimistically against the logical path because the scope
        had no pointer tree: any pointer tree appearing since — the sentinel —
        is itself the move, one call instead of a wave. *liveness* adds the
        space's metadata to the same wave: a whole-space delete commits by
        removing it, without advancing a pointer, so a pointer-only recheck
        would accept a listing read across a partially cleaned dead space.
        """
        if fast:
            checks: list[bool] = []
            calls: list[Callable[[], None]] = [
                lambda: checks.append(self._store._directory_exists(self._pointer_root))
            ]
            if liveness is not None:
                calls.append(lambda: checks.append(not self._store._file_exists(liveness)))
            self._store._together(calls)
            return any(checks)
        paths: dict[str, str] = {}
        if self._user_key is not None:
            paths[""] = self._store._pointer_path(self._pointer_root, ())
        for target in covering:
            paths["/".join(target)] = self._store._pointer_path(self._pointer_root, target)
        fresh, live = self._store._probe_pointers(paths, liveness=liveness)
        if not live:
            return True  # The space's metadata went: the whole scope moved.
        return any(fresh.get(key) != snapshot.get(key) for key in paths)

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        # The request's one bounded cleanup step follows its outermost
        # successful exclusive scope, written to or not, after that lock's
        # lease closes — never a failed acquisition, never once per nested lock.
        state = getattr(self._store._cleanup_depth, "state", None)
        if state is None:
            state = {"depth": 0}
            self._store._cleanup_depth.state = state
        state["depth"] += 1
        outermost = state["depth"] == 1
        held = False
        try:
            with self._store._name_lock(
                self._scope, name, query_name="lock_space_scope"
            ) as acquired:
                held = acquired
                yield acquired
        finally:
            state["depth"] -= 1
            if outermost and held and sys.exc_info()[0] is None:
                self._store._drain_piggyback()

    # ── reads ───────────────────────────────────────────────

    def _directory_at(
        self,
        parts: Sequence[str],
        target: str,
        snapshot: dict,
        *,
        plain: bool | None = None,
    ) -> bool:
        """A directory at the logical path, plain or at its generation.

        *plain* is the caller's own answer for the target address, when a
        wave already read it; a resolution that lands on that same address
        adds nothing, so it is not read again.
        """
        if plain is None:
            plain = self._store._directory_exists(target)
        if plain:
            return True
        directory = self._resolve(parts, include_self=True, snapshot=snapshot)
        if directory is None or directory[0] == target:
            return False  # The same address the plain check covered.
        return self._store._directory_exists(directory[0])

    def _read_outcome(
        self,
        parts: Sequence[str],
        target: str,
        raw: bytes | None,
        is_directory: bool,
        snapshot: dict,
    ) -> dict:
        """One read's answer from its bytes, shared by the single and batch
        paths: a directory's kind decides NotFound from corrupt data."""
        if raw is not None:
            return _decode_stored_json(raw)
        if is_directory:
            # A directory at the path: a deleted one (its pointer advanced,
            # the named generation not materialized) answers NotFound like
            # its listing; a live or re-created one is corrupt data.
            generation = snapshot.get("/".join(parts))
            materialized = generation is not None and self._store._directory_exists(
                f"{target}.g{generation}"
            )
            if generation is not None and not materialized:
                raise NotFound("Space directory not found") from None
            raise CorruptData("Expected a space file, found a directory") from None
        raise NotFound("Space file not found") from None

    def read_json(self, path: str) -> dict:
        parts = _validate_segments(path)
        # No locks: a single-file read is linearizable through the pointer
        # consult (module docstring). The download rides the wave against
        # the logical path; reuse it once resolution and liveness hold.
        logical = f"{self._store._join(self._scope)}/{'/'.join(parts)}"
        # The covering pointers include the path's own slot, so a read sees
        # a detached directory at its own logical path.
        snapshot, alive, optimistic, fast = self._probe_scope(
            self._covering(parts, include_self=True),
            liveness=self._alive_path(),
            optimistic=[
                lambda: self._store._try_download(logical),
                lambda: self._store._directory_exists(logical),
            ],
        )
        if not alive:
            raise NotFound("Space not found")
        reused = False
        target = logical
        if fast:
            raw, is_directory = optimistic
            reused = True
        else:
            resolved = self._resolve(parts, include_self=False, snapshot=snapshot)
            if resolved is None:
                raise NotFound("Space not found")
            target = f"{resolved[0]}/{parts[-1]}"
            if target == logical:
                raw, is_directory = optimistic  # resolution picked it already
                reused = True
                if raw is None and not is_directory:
                    # A re-created directory lives at the generation address,
                    # which the wave's plain-path probe cannot see; the plain
                    # answer itself is the wave's, not a second read.
                    is_directory = self._directory_at(parts, target, snapshot, plain=is_directory)
            else:
                raw = self._store._try_download(target)
                is_directory = raw is None and self._directory_at(parts, target, snapshot)
        # A whole-scope delete can drain the pointer tree between the wave's liveness
        # answer and its pointer probes, so returned bytes re-check liveness.
        if reused and raw is not None and not self._scope_alive_now(snapshot):
            raise NotFound("Space not found") from None
        return self._read_outcome(parts, target, raw, is_directory, snapshot)

    def list_paths(self, path: str) -> list[str]:
        return self._listed(_validate_segments(path))

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        # Each page reads the directory; see the deployment README for costs.
        names = self._listed(_validate_segments(path))
        start = 0 if after is None else bisect.bisect_right(names, after)
        page = names[start : start + limit]
        return page, start + limit < len(names)

    def _listed(self, parts: Sequence[str], *, snapshot: dict | None = None) -> list[str]:
        """One directory's logical child names, with the atomicity re-checked.

        A listing is a multi-entry observation: the directory itself is read
        optimistically against the logical path in the probe wave — valid
        whenever the scope has no pointer tree, since the logical path is then
        the physical one — and the covering pointers are re-probed afterwards,
        so a committed deletion underneath makes the read repeat once (its
        fresh resolution answers what the tree is now) or answer ``NotFound``
        if the tree moved again. The reader never observes a partly drained
        old generation.
        """
        logical = f"{self._store._join(self._scope)}/{'/'.join(parts)}"
        covering = self._covering(parts, include_self=True)
        fast = snapshot is None
        if fast:
            snapshot, alive, optimistic, fast = self._probe_scope(
                covering,
                liveness=self._alive_path(),
                optimistic=[self._read_entries_at(logical)],
            )
        else:
            # A batch's shared snapshot: resolve from it, and read directly —
            # its wave already proved the scope live and pointer-free or not.
            alive = True
            optimistic = [self._read_entries_at(logical)()] if snapshot == {} else []
            fast = optimistic != []
        if not alive:
            raise NotFound("Space not found")
        if fast:
            entries = optimistic[0]
            if entries is None:
                raise NotFound("Space directory not found") from None
            if self._moved({}, covering, fast=True, liveness=self._alive_path()):
                return self._relisted(parts)
            return self._present(entries, {})
        resolved = self._resolve(parts, include_self=True, snapshot=snapshot, alive=True)
        if resolved is None:
            raise NotFound("Space not found")
        directory, snapshot = resolved
        if directory == logical and optimistic:
            # Resolution picked the directory the optimistic read read; the
            # pointer and liveness re-check below is the freshness fence.
            entries = optimistic[0]
            if entries is None:
                raise NotFound("Space directory not found") from None
            detached = self._child_generations(entries, parts)
        else:
            entries, detached = self._read_listing(directory, parts)
        if self._moved(snapshot, covering, liveness=self._alive_path()):
            return self._relisted(parts)
        return self._present(entries, detached)

    def _read_entries_at(self, directory: str) -> Callable[[], list[Any] | None]:
        """Read a directory's entries as a wave call, NotFound becoming ``None``."""

        def read() -> list[Any] | None:
            try:
                return self._store._list_directory(directory)
            except NotFound:
                return None

        return read

    def _relisted(self, parts: Sequence[str]) -> list[str]:
        """Read a listing once more after a covering pointer moved."""
        resolved = self._directory(parts, alive=True)
        if resolved is None:
            raise NotFound("Space not found")
        directory, snapshot = resolved
        entries, detached = self._read_listing(directory, parts)
        if self._moved(
            snapshot, self._covering(parts, include_self=True), liveness=self._alive_path()
        ):
            raise NotFound("Space directory not found") from None
        return self._present(entries, detached)

    def _read_listing(
        self, directory: str, parts: Sequence[str]
    ) -> tuple[list[tuple[str, bool, int | None]], dict[str, int]]:
        """The directory's entries and its detached children's generations.

        The pointer values come from the physical entries themselves: each
        directory entry names either a live generation (``<name>.g<n>``) or a
        plain directory, and the entry's logical name is what its pointer
        names. Probing exactly those pointers keeps a listing's work bounded
        by the entries present — the pointer mirror keeps every historical
        deletion forever, so enumerating the mirror slot would make each
        listing cost work proportional to the scope's whole deletion history.
        """
        entries = self._read_entries_at(directory)()
        if entries is None:
            raise NotFound("Space directory not found") from None
        return entries, self._child_generations(entries, parts)

    def _child_generations(
        self, entries: list[tuple[str, bool, int | None]], parts: Sequence[str]
    ) -> dict[str, int]:
        """The live generations of the directory's detached children, from the
        entries' own names."""
        wanted: set[str] = set()
        for name, is_dir, _ in entries:
            if not is_dir:
                continue
            match = _GENERATION_SUFFIX.search(name)
            wanted.add(name[: match.start()] if match is not None else name)
        pointer_paths = {
            name: self._store._pointer_path(self._pointer_root, (*parts, name)) for name in wanted
        }
        detached = self._store._probe_pointers(pointer_paths)[0] if pointer_paths else {}
        return {
            name: generation for name, generation in detached.items() if generation is not None
        }

    def _present(
        self, entries: list[tuple[str, bool, int | None]], detached: dict[str, int]
    ) -> list[str]:
        """Physical entries as the directory's logical children, sorted.

        A detached child's live generation presents under its plain name;
        the doomed plain child and stale generations are hidden.
        """
        names: list[str] = []
        for name, is_dir, _ in entries:
            if not is_dir:
                # Files never have generations; pointer files live in the
                # scope root's mirror tree, never in an inner directory.
                names.append(name)
                continue
            match = _GENERATION_SUFFIX.search(name)
            if match is not None:
                plain = name[: match.start()]
                live = detached.get(plain)
                if live is None or match.group(1) != str(live):
                    continue  # A stale generation: doomed, hidden.
                names.append(plain)
                continue
            if name in detached:
                continue  # The plain name is the doomed tree: hidden.
            names.append(name)
        return sorted(names)

    # ── writes ──────────────────────────────────────────────

    def create_json(self, path: str, value: dict) -> None:
        parts = _validate_segments(path)
        encoded = _encode(value)
        # Shared on the scope root and each ancestor, exclusive on the
        # target's key, so a file and a directory never commit at one logical
        # path together; the parent check rides the probe wave.
        with self._store._hold_shared_chain(
            self._scope, parts[:-1], query_name="create_space_file"
        ) as held:
            if not held:
                raise self._store._busy()
            with self._store._hold_exclusive_dir(
                self._scope, parts, query_name="create_space_file"
            ) as target:
                if not target:
                    raise self._store._busy()
                self._create_within(parts, encoded)

    def _create_within(self, parts: Sequence[str], encoded: bytes) -> None:
        chain = "/".join(parts[:-1])
        logical = f"{self._store._join(self._scope)}/{chain}" if chain else self._scope_root()
        # The covering pointers include the target's own slot: a
        # directory may occupy the same logical path at a generation
        # address, which the plain-path checks cannot see.
        snapshot, alive, optimistic, fast = self._probe_scope(
            self._covering(parts, include_self=True),
            liveness=self._alive_path(),
            optimistic=[lambda: self._store._directory_exists(logical)],
        )
        if not alive:
            raise NotFound("Space not found")
        if fast:
            parent, parent_exists = logical, optimistic[0]
        else:
            resolved = self._resolve(parts, include_self=False, snapshot=snapshot)
            if resolved is None:
                raise NotFound("Space not found")
            parent, _ = resolved
            if parent == logical:
                # Resolution picked the path the optimistic check read.
                parent_exists = optimistic[0]
            else:
                parent_exists = self._store._directory_exists(parent)
            # A live directory at the generation address is a conflict; a
            # retired one still at the plain slot is cleared first.
            target = f"{parent}/{parts[-1]}"
            directory = self._resolve(parts, include_self=True, snapshot=snapshot)
            if directory is not None and directory[0] != target:
                if self._store._directory_exists(directory[0]):
                    raise Conflict("Space file already exists", reason="already_exists") from None
                if self._store._directory_exists(target):
                    self._store._clear_retired_slot(target)
        if not parent_exists:
            raise NotFound("Space directory not found")
        if not self._store._upload_create_only(f"{parent}/{parts[-1]}", encoded):
            raise Conflict("Space file already exists", reason="already_exists")

    def _scope_root(self) -> str:
        """The scope's plain root path."""
        return self._store._join(self._scope)

    def mkdirs(self, path: str) -> None:
        parts = _validate_segments(path)
        # The shared chain covers the ancestors; the target's own key is
        # exclusive, so both kinds of creation serialize at one path.
        with self._store._hold_shared_chain(
            self._scope, parts[:-1], query_name="make_space_directories"
        ) as held:
            if not held:
                raise self._store._busy()
            with self._store._hold_exclusive_dir(
                self._scope, parts, query_name="make_space_directories"
            ) as target:
                if not target:
                    raise self._store._busy()
                self._materialize(parts)

    def _materialize(self, parts: Sequence[str]) -> None:
        errors = _errors()
        snapshot, alive, _, _ = self._probe_scope(
            self._covering(parts, include_self=True), liveness=self._alive_path()
        )
        if not alive and not self._create_root:
            raise NotFound("Space not found")
        resolved = self._resolve(parts, include_self=True, snapshot=snapshot, alive=alive)
        if resolved is None:
            if not self._create_root:
                raise NotFound("Space not found")
            # A deleted user scope: resolve without its liveness gate, so
            # the call below materializes the live generation — reborn.
            resolved = self._resolve(parts, include_self=True, snapshot=snapshot)
            if resolved is None:
                raise NotFound("Space not found")
        directory, _ = resolved
        # No logical ancestor may be a file, whichever generation its slot
        # resolves beside: a chain over one would put children under a
        # logical file. The checks share one wave; the target is below.
        blocking: list[bool] = []
        self._store._together(
            [
                lambda path=path: blocking.append(self._store._file_exists(path))
                for path in self._ancestor_files(parts, snapshot)
            ]
        )
        if any(blocking):
            raise InvalidInput("A space file is in the way of that directory") from None
        # A file can occupy the same logical path while the directory's
        # generation address leaves its physical slot free; the API only
        # rejects the plain representation.
        plain = f"{directory.rsplit('/', 1)[0]}/{parts[-1]}"
        if plain != directory and self._store._file_exists(plain):
            raise InvalidInput("A space file is in the way of that directory") from None
        try:
            # One call creates the deepest directory and with it every
            # missing ancestor — including a detached ancestor's live
            # generation, which is how a scope or directory is reborn.
            self._store._client.files.create_directory(directory)
        except (errors.BadRequest, errors.AlreadyExists, errors.ResourceConflict):
            raise InvalidInput("A space file is in the way of that directory") from None

    def _ancestor_files(self, parts: Sequence[str], snapshot: dict) -> list[str]:
        """The physical path a file at each proper ancestor of *parts* takes.

        Each ancestor's slot is beside its own parent's resolved generation,
        so the first segment's slot sits beside the scope root itself.
        """
        files: list[str] = []
        for index in range(len(parts) - 1):
            parent = self._resolve(parts[:index], include_self=True, snapshot=snapshot)
            if parent is None:
                continue
            files.append(f"{parent[0]}/{parts[index]}")
        return files

    def delete_tree(self, path: str) -> None:
        parts = _validate_segments(path)
        # A file has no generations: one physical delete, atomic in the API,
        # which a racing create of the same path either precedes or follows.
        resolved = self._directory(parts, alive=True)
        if resolved is None:
            return  # The scope is gone; nothing of it is left to delete.
        if not self._store._directory_exists(resolved[0]):
            parent = self._resolve_parent(parts, resolved[1])
            self._store._delete_file(f"{parent}/{parts[-1]}")
            return
        # A directory: shared locks on its ancestors (a scope deletion waits) and an
        # exclusive lock on it; resolve under them so a stale snapshot can't roll the
        # pointer back. The note goes first, and the marker upload commits.
        with self._store._hold_shared_chain(
            self._scope, parts[:-1], query_name="delete_space_tree"
        ) as chain:
            if not chain:
                raise self._store._busy()
            with self._store._hold_exclusive_dir(
                self._scope, parts, query_name="delete_space_tree"
            ) as held:
                if not held:
                    raise self._store._busy()
                resolved = self._resolve(parts, include_self=True)
                if resolved is None:
                    return  # Deleted by another request while this one waited.
                directory, snapshot = resolved
                if not self._store._directory_exists(directory):
                    parent = self._resolve_parent(parts, snapshot)
                    self._store._delete_file(f"{parent}/{parts[-1]}")
                    return
                current = snapshot.get("/".join(parts))
                self._store._note_trash(
                    {
                        "kind": "dir",
                        "scope": self._scope,
                        "parts": list(parts),
                        "generation": current or 0,
                        # The generations the resolution itself used: the
                        # scope root's own, then one per logical part.
                        "root": snapshot.get("") if self._user_key else None,
                        "resolved": [
                            snapshot.get("/".join(parts[: index + 1]))
                            for index in range(len(parts))
                        ],
                        "doomed": directory,
                    }
                )
                self._store._publish_generation(
                    self._store._pointer_path(self._pointer_root, parts), current
                )

    def _resolve_parent(self, parts: Sequence[str], snapshot: dict[str, int | None]) -> str:
        """The file target's parent from an existing snapshot, with no further call."""
        resolved = self._resolve(parts, include_self=False, snapshot=snapshot)
        if resolved is None:
            raise NotFound("Space not found")
        return resolved[0]

    # ── batched reads ───────────────────────────────────────

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """Read several JSON objects together: one probe wave, one read wave.

        The window is a multi-entry observation, so its covering pointers
        are re-probed after the reads: a path a committed deletion moved
        underneath is answered by reading it once more, whose fresh
        resolution says what the tree is now.
        """
        return self._read_batch(paths, self._read_one)

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """List several directories together, each outcome its own listing's."""
        return self._read_batch(paths, self._list_one)

    @staticmethod
    def _read_each(
        outcomes: list[BatchResult | None],
        entries: Sequence[tuple[int, tuple[str, ...]]],
        read_one: Callable[..., Any],
    ) -> list[BatchResult]:
        """Answer each path by its own resolution, as reading it alone does.

        The shared probe met a corrupt pointer under one branch; resolving
        each path apart keeps the others' answers.
        """
        for index, parts in entries:
            try:
                outcomes[index] = BatchResult(value=read_one(parts, snapshot=None))
            except Exception as error:  # noqa: BLE001 - reported per path
                outcomes[index] = BatchResult(error=error)
        return [outcome or BatchResult() for outcome in outcomes]

    def _read_batch(
        self,
        paths: Sequence[str],
        read_one: Callable[..., Any],
    ) -> list[BatchResult]:
        outcomes: list[BatchResult | None] = [None] * len(paths)
        entries: list[tuple[int, tuple[str, ...]]] = []
        for index, path in enumerate(paths):
            try:
                entries.append((index, _validate_segments(path)))
            except InvalidInput as error:
                outcomes[index] = BatchResult(error=error)
        if not entries:
            return [outcome or BatchResult() for outcome in outcomes]

        # One probe wave covers every path's ancestors (and each path's own
        # directory, which a listing resolves); the scope's liveness rides it.
        covering: dict[int, list[tuple[str, ...]]] = {}
        targets: list[tuple[str, ...]] = []
        for index, parts in entries:
            own = self._covering(parts, include_self=True)
            covering[index] = own
            targets.extend(own)
        liveness = self._alive_path()
        try:
            batch_snapshot, alive, _, _ = self._probe_scope(targets, liveness=liveness)
        except CorruptData:
            return self._read_each(outcomes, entries, read_one)
        snapshot = batch_snapshot

        def read_at(parts: tuple[str, ...]) -> BatchResult:
            if not alive:
                return BatchResult(error=NotFound("Space not found"))
            try:
                # The batch's shared snapshot resolves each path: one probe
                # wave served the whole window, not one per path.
                return BatchResult(value=read_one(parts, snapshot=batch_snapshot))
            except Exception as error:  # noqa: BLE001 - reported per path
                return BatchResult(error=error)

        answers = self._store._together(
            [lambda parts=parts: read_at(parts) for _, parts in entries]
        )
        # Re-probe the window's pointers and the space's liveness — a
        # whole-space delete commits without advancing a pointer — and read
        # a moved path once more; a pointer-free scope costs one call.
        try:
            fresh, still_alive, _, _ = self._probe_scope(targets, liveness=self._alive_path())
        except CorruptData:
            return self._read_each(outcomes, entries, read_one)
        moved_keys = {key for key, generation in fresh.items() if snapshot.get(key) != generation}
        if not still_alive:
            moved_keys.add("__space_gone__")

        def answer(index: int, parts: tuple[str, ...], base: BatchResult) -> BatchResult:
            if (
                "__space_gone__" not in moved_keys
                and not any("/".join(target) in moved_keys for target in covering[index])
                and not (self._user_key is not None and "" in moved_keys)
            ):
                return base
            try:
                return BatchResult(value=read_one(parts, snapshot=None))
            except Exception as error:  # noqa: BLE001 - reported per path
                return BatchResult(error=error)

        for (index, parts), base in zip(entries, answers, strict=True):
            outcomes[index] = answer(index, parts, base)
        return [outcome or BatchResult() for outcome in outcomes]

    def _read_one(self, parts: Sequence[str], *, snapshot: dict | None = None) -> dict:
        """One path's read: resolution, download, and the shared outcome."""
        if snapshot is None:
            snapshot, alive, _, _ = self._probe_scope(
                self._covering(parts, include_self=True), liveness=self._alive_path()
            )
            if not alive:
                raise NotFound("Space not found")
        resolved = self._resolve(parts, include_self=False, snapshot=snapshot)
        if resolved is None:
            raise NotFound("Space not found")
        target = f"{resolved[0]}/{parts[-1]}"
        raw = self._store._try_download(target)
        is_directory = raw is None and self._directory_at(parts, target, snapshot)
        return self._read_outcome(parts, target, raw, is_directory, snapshot)

    def _list_one(self, parts: Sequence[str], *, snapshot: dict | None = None) -> list[str]:
        """One path's listing inside a batch: the same re-checked read."""
        return self._listed(tuple(parts), snapshot=snapshot)
