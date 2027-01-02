"""Space store: space metadata and the create-only JSON files spaces keep.

A space's metadata (owner and name) is one small record. Everything else a
space holds (published revisions, publication, records, comments, the action
ledger and rule state) lives in create-only JSON files under its own scope, which
:mod:`omnigent.spaces.documents` builds revisioned records on. Each user also
has a file scope of their own: their shelf (pins and the spaces shown beside each
of their sessions), and what they keep for each space they worked on (drafts,
their records of its viewer collections, their space session).

The default implementation keeps everything under ``<data_dir>/spaces``
(:class:`~omnigent.stores.space_store.local.LocalSpaceStore`). A deployment
can pass another implementation to ``create_app(space_store=...)``; ``designs/SPACES.md``
describes what a database-backed one maps each operation to.

Paths given to :class:`SpaceFiles` are relative POSIX paths such as
``"data/cards/c1/00000001.json"``; implementations reject absolute paths,
``.``/``..`` segments, empty segments and backslashes.
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

# One bounded cleanup step per serving request: the route wrapper installs a
# mutable box here before running the handler, and the store's piggyback
# checks and sets it. Absent (outside a route), each outermost lock scope
# keeps its own step.
request_cleanup_state: ContextVar[dict | None] = ContextVar(
    "omnigent_space_request_cleanup", default=None
)

__all__ = [
    "MAX_FILE_BYTES",
    "MAX_OWNED_PAGE_SIZE",
    "MAX_SPACE_NAME_CHARS",
    "OWNS_ANY_PAGES",
    "SPACE_ID_PATTERN",
    "AccessWithheld",
    "BatchResult",
    "Busy",
    "CapacityExceeded",
    "Conflict",
    "CorruptData",
    "InvalidInput",
    "NotFound",
    "PrefixedFiles",
    "Space",
    "SpaceFiles",
    "SpaceStore",
    "StoreError",
    "is_space_id",
    "validate_relative_path",
]

# The largest JSON file a space keeps; a revision's HTML is the largest one.
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_SPACE_NAME_CHARS = 120
# The most spaces one page of a user's own spaces holds.
MAX_OWNED_PAGE_SIZE = 200
# Pages of a user's spaces one owns_any call reads before it answers that some may remain.
OWNS_ANY_PAGES = 64


# ---------------------------------------------------------------------------
# Errors shared by the store and the document store built on it.


class StoreError(Exception):
    """Base class of every typed space storage error."""

    code = "STORE_ERROR"


class NotFound(StoreError):
    """The space, record or file does not exist."""

    code = "NOT_FOUND"


class AccessWithheld(NotFound):
    """The deployment's policy keeps it from the viewer for now, or couldn't be read.

    Answered exactly like :class:`NotFound`; links the viewer saved to it are kept.
    """


class Conflict(StoreError):
    """Create-only collision, stale ``if_version`` or operation id reuse.

    ``reason`` is one of ``already_exists``, ``version_mismatch``,
    ``concurrent_write``, ``operation_reuse`` or the generic ``conflict``.
    ``current_version`` is the record's newest version token when known.
    """

    code = "CONFLICT"

    def __init__(
        self, message: str, *, reason: str = "conflict", current_version: str | None = None
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.current_version = current_version


class Busy(StoreError):
    """A coordination lock was held by another writer; retry the request.

    Distinct from :class:`Conflict`: the one store operation that answered busy
    neither happened nor collided, so no caller may read it as an existing
    file. Earlier operations of the same request may have committed.
    """

    code = "BUSY"

    def __init__(self, message: str = "The space files are busy; try again") -> None:
        super().__init__(message)
        self.reason = "busy"


class InvalidInput(StoreError):
    """The request is malformed, out of bounds, or names another scope.

    ``details`` is machine-readable context the API returns with the error, e.g.
    which field of a record failed its schema.
    """

    code = "INVALID_INPUT"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details


class CapacityExceeded(StoreError):
    """A bounded resource (revisions, records, listing size) is full.

    ``details`` is machine-readable context the API returns with the error.
    """

    code = "CAPACITY_EXCEEDED"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details = details


class CorruptData(StoreError):
    """Stored state fails validation (digest, chain, identity, bounds)."""

    code = "CORRUPT_DATA"

    def __init__(
        self, message: str, *, collection: str | None = None, doc_id: str | None = None
    ) -> None:
        super().__init__(message)
        self.collection = collection
        self.doc_id = doc_id


def _user_key(user_id: str, registration: str | None = None) -> str:
    """A user's directory key: a stable hash no file name has to be quoted for.

    A JSON array keeps the parts apart whatever characters a user ID holds.
    """
    parts = [user_id] if registration is None else [user_id, registration]
    material = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _reject_nonfinite(value: str) -> None:
    raise ValueError(f"Non-finite JSON number {value}")


def _encode(value: dict) -> bytes:
    """Encode one file's JSON object compactly, refusing values a file can't hold."""
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidInput("Expected a finite JSON object") from exc
    encoded = raw.encode("utf-8")
    if len(encoded) > MAX_FILE_BYTES:
        raise CapacityExceeded("Space file exceeds its size limit")
    return encoded


def _decode_stored_json(raw: bytes) -> dict:
    """Decode one stored file's bytes, failing closed on anything but an object."""
    if len(raw) > MAX_FILE_BYTES:
        raise CorruptData("Space file exceeds its size limit")
    try:
        value = json.loads(raw, parse_constant=_reject_nonfinite)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise CorruptData("Space file is not valid JSON") from exc
    if not isinstance(value, dict):
        raise CorruptData("Space file must hold a JSON object")
    return value


# The shape of a space's metadata file; every store keeps the same one, so tools
# built on one store read another's spaces.
_METADATA_KIND = "omnigent.space.v1"
_METADATA_FILE = "space.json"
_OWNER_SEGMENT = re.compile(r"s[0-9]{8}")


def _space_metadata(space: Space, segment: str) -> dict:
    """One space's metadata file content, naming the owner segment holding its marker."""
    return {
        "kind": _METADATA_KIND,
        "id": space.id,
        "owner_id": space.owner_id,
        "name": space.name,
        "created_at": space.created_at,
        "owner_segment": segment,
        "owner_registration": space.owner_registration,
    }


def _space_record_from_metadata(space_id: str, value: dict) -> tuple[Space, str] | None:
    """The space and its owner segment from a metadata file's JSON object.

    :raises CorruptData: When the object is not this store's metadata shape.
    """
    owner, name = value.get("owner_id"), value.get("name")
    created_at = value.get("created_at")
    segment, registration = value.get("owner_segment"), value.get("owner_registration")
    if (
        value.get("kind") != _METADATA_KIND
        or value.get("id") != space_id
        or not isinstance(owner, str)
        or not isinstance(name, str)
        or not isinstance(created_at, int | float)
        or not isinstance(segment, str)
        or _OWNER_SEGMENT.fullmatch(segment) is None
        or not (registration is None or isinstance(registration, str))
    ):
        raise CorruptData("Invalid space metadata")
    return (
        Space(
            id=space_id,
            owner_id=owner,
            name=name,
            created_at=float(created_at),
            owner_registration=registration,
        ),
        segment,
    )


def validate_relative_path(path: str) -> tuple[str, ...]:
    """Split a :class:`SpaceFiles` path into its segments, refusing unsafe ones.

    :param path: e.g. ``"data/cards/c1/00000001.json"``.
    :returns: The segments, e.g. ``("data", "cards", "c1", "00000001.json")``.
    :raises InvalidInput: For an empty or absolute path, ``.``/``..`` or empty
        segments, backslashes or non-printable characters.
    """
    if not isinstance(path, str) or not path or not path.isprintable() or "\\" in path:
        raise InvalidInput("Invalid space file path")
    parts = tuple(path.split("/"))
    if path.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise InvalidInput("Invalid space file path")
    return parts


# ---------------------------------------------------------------------------
# Interfaces


@dataclass(frozen=True)
class Space:
    """One space's metadata.

    :param id: 32 lowercase hex characters, e.g. ``"3f2a…"`` (a UUID without dashes).
    :param owner_id: The owner's user ID, e.g. ``"alice@example.com"``.
    :param name: Display name, 1 to :data:`MAX_SPACE_NAME_CHARS` characters.
    :param created_at: Epoch seconds.
    :param owner_registration: The owner's account registration, for a server with built-in
        accounts, or ``None``. A password change keeps it; a username registered again gets
        a new one, so the new account never owns the old one's spaces.
    """

    id: str
    owner_id: str
    name: str
    created_at: float
    owner_registration: str | None = None


@dataclass(frozen=True)
class BatchResult:
    """One path's outcome from a batched read: its value, or the error it raised.

    A batch hook reports per-path outcomes instead of raising, so its caller can
    consume them in its own order. ``error`` is the exception the one-at-a-time
    read of that path would have raised; re-raising it reproduces that read.
    """

    value: Any = None
    error: Exception | None = None
    #: The bytes *value* was decoded from, when the store gives them (see
    #: :meth:`SpaceFiles.read_json_raw`).
    raw: bytes | None = None


class SpaceFiles(ABC):
    """Create-only JSON files in one scope (a space's, or one user's shelf).

    There is no overwrite: the document store derives every change as a new
    file, so implementations only need an atomic create. Deleting is optional
    (:meth:`delete_tree`); it lets the document store give a deleted record's
    capacity back, and without it a collection's record IDs are used up for good.
    """

    #: Whether :meth:`delete_tree` is implemented.
    supports_delete: bool = False
    #: Whether the batch hooks (:meth:`read_json_batch`, :meth:`list_paths_batch`)
    #: answer several paths more cheaply than reading them one at a time. A store
    #: whose reads are remote calls sets this; the document store's bulk list read
    #: then reads ahead through the hooks, and otherwise reads as it always has.
    batches_reads: bool = False

    def delete_tree(self, path: str) -> None:
        """Delete a file, or a directory with everything under it; nothing if it is missing.

        Readers see the whole tree disappear at once, never part of it. A store that
        deletes must also implement :meth:`exclusive`.
        """
        raise NotImplementedError

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:  # noqa: ARG002
        """Hold the lock *name* in this scope against every process using the same storage,
        for a check and the deletion it allows; yields whether it is held. A store that
        cannot delete has nothing to guard and yields ``True``.
        """
        yield True

    @abstractmethod
    def read_json(self, path: str) -> dict:
        """Read one JSON object.

        :raises NotFound: When the file does not exist.
        :raises CorruptData: When its content is not a JSON object within
            :data:`MAX_FILE_BYTES`.
        """

    def read_json_raw(self, path: str) -> tuple[dict, bytes | None]:
        """Read one JSON object as :meth:`read_json` does, with the bytes it was decoded from.

        The owner cache holds those bytes rather than encode the object again. The default has
        no bytes to give (``None``), and the cache then reads such a file through uncached.
        """
        return self.read_json(path), None

    @abstractmethod
    def create_json(self, path: str, value: dict) -> None:
        """Create a file atomically, never replacing one.

        Readers never see a partly written file.

        :raises Conflict: When the file already exists.
        :raises NotFound: When its parent directory does not exist, or the space
            whose scope this is was deleted.
        :raises CapacityExceeded: When the encoded value exceeds :data:`MAX_FILE_BYTES`.
        """

    @abstractmethod
    def list_paths(self, path: str) -> list[str]:
        """Names of a directory's direct children, sorted.

        Read-after-write consistent with :meth:`create_json` and :meth:`mkdirs`.

        :raises NotFound: When the directory does not exist.
        :raises CapacityExceeded: Rather than return a truncated listing.
        """

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        """Up to *limit* of a directory's child names that sort after *after*, in order.

        :returns: The names and whether more follow. Callers page through a directory with
            this instead of :meth:`list_paths`, so a database store answers each page with a
            bounded index range scan. The default reads the whole listing; a store that can
            seek should override it.
        :raises NotFound: When the directory does not exist.
        """
        names = self.list_paths(path)
        start = 0 if after is None else bisect.bisect_right(names, after)
        page = names[start : start + limit]
        return page, start + limit < len(names)

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """Read several JSON objects, one :class:`BatchResult` per path, in *paths* order.

        Only the document store's list read uses this (``data.v1.list``); a store
        that can answer many reads together overrides it, and one that cannot
        leaves it: the default reads each path with :meth:`read_json` one at a
        time and captures its outcome, so every path's checks and errors are
        exactly the one-at-a-time read's.
        """
        results: list[BatchResult] = []
        for path in paths:
            try:
                value, raw = self.read_json_raw(path)
                results.append(BatchResult(value=value, raw=raw))
            except Exception as error:  # noqa: BLE001 - reported per path
                results.append(BatchResult(error=error))
        return results

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """List several directories, one :class:`BatchResult` per path, in *paths* order.

        Each value is what :meth:`list_paths` returns for its path: the directory's
        sorted child names. As with :meth:`read_json_batch`, only the document
        store's list read uses this, and the default reads them one at a time.
        """
        results: list[BatchResult] = []
        for path in paths:
            try:
                results.append(BatchResult(value=self.list_paths(path)))
            except Exception as error:  # noqa: BLE001 - reported per path
                results.append(BatchResult(error=error))
        return results

    @abstractmethod
    def mkdirs(self, path: str) -> None:
        """Create a directory and its missing ancestors within the scope; idempotent.

        :raises NotFound: When the space whose scope this is was deleted; a
            space's scope is never created again once it is gone.
        """


class PrefixedFiles(SpaceFiles):
    """Another scope's files under one directory, as a scope of their own (a space's
    ``code/``, which is all a template grant reaches)."""

    def __init__(self, inner: SpaceFiles, prefix: str) -> None:
        validate_relative_path(prefix)
        self._inner = inner
        self._prefix = prefix
        self.supports_delete = inner.supports_delete

    @property
    def batches_reads(self) -> bool:  # type: ignore[override]
        # Asked only when a list reads in bulk, so the inner store decides then,
        # not on every access.
        return self._inner.batches_reads

    def _path(self, path: str) -> str:
        validate_relative_path(path)
        return f"{self._prefix}/{path}"

    def delete_tree(self, path: str) -> None:
        self._inner.delete_tree(self._path(path))

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        # The name full-scope users of these files lock, so both sides exclude each other.
        with self._inner.exclusive(f"{self._prefix}/{name}") as held:
            yield held

    def read_json(self, path: str) -> dict:
        return self._inner.read_json(self._path(path))

    def read_json_raw(self, path: str) -> tuple[dict, bytes | None]:
        return self._inner.read_json_raw(self._path(path))

    def create_json(self, path: str, value: dict) -> None:
        self._inner.create_json(self._path(path), value)

    def list_paths(self, path: str) -> list[str]:
        return self._inner.list_paths(self._path(path))

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        return self._inner.list_page(self._path(path), after=after, limit=limit)

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        return self._batch(paths, self._inner.read_json_batch)

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        return self._batch(paths, self._inner.list_paths_batch)

    def _batch(
        self, paths: Sequence[str], forward: Callable[[Sequence[str]], list[BatchResult]]
    ) -> list[BatchResult]:
        # A path outside the scope is refused per path, exactly as reading it alone
        # is, so a batch's every outcome answers one path.
        results: list[BatchResult | None] = [None] * len(paths)
        forwarded: list[tuple[int, str]] = []
        for index, path in enumerate(paths):
            try:
                forwarded.append((index, self._path(path)))
            except Exception as error:  # noqa: BLE001 - reported per path
                results[index] = BatchResult(error=error)
        if forwarded:
            batched = forward([prefixed for _, prefixed in forwarded])
            for (index, _), result in zip(forwarded, batched, strict=True):
                results[index] = result
        return [result if result is not None else BatchResult() for result in results]

    def mkdirs(self, path: str) -> None:
        self._inner.mkdirs(self._path(path))


# A space's ID is its store's: 1 to 64 lowercase letters, digits, "_" or "-", starting with a
# letter or digit (the file store uses 32 hex digits; another store may use, say, decimal IDs).
SPACE_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def is_space_id(value: object) -> bool:
    """Whether *value* has the form of a space ID (any store's)."""
    return isinstance(value, str) and SPACE_ID_PATTERN.fullmatch(value) is not None


class SpaceStore(ABC):
    """Space metadata plus each space's and each user's :class:`SpaceFiles`.

    Implementations are synchronous and thread-safe; the routes call them from
    worker threads. Access control is not the store's: callers authorize first.
    """

    #: Whether every write this store makes checks the write fence
    #: (:func:`~omnigent.stores.space_store.deadline.check_write_fence`) before each mutation
    #: and right before each commit. The owner cache serves cached reads only over a store
    #: that does, whatever the ownership provider attests; ``False`` by default.
    runs_write_fence: bool = False

    def __init__(self, storage_location: str) -> None:
        """
        :param storage_location: Backend-specific location, e.g. the directory
            ``"/home/alice/.omnigent/spaces"`` or a database URI.
        """
        self.storage_location = storage_location

    @abstractmethod
    def create(self, owner_id: str, name: str, *, owner_registration: str | None = None) -> Space:
        """Create a space with a new ID (see :data:`SPACE_ID_PATTERN`), owned by *owner_id*.

        IDs are never reused, even after a delete: grants and cleanup rely on that.

        :param owner_registration: See :attr:`Space.owner_registration`.
        """

    @abstractmethod
    def get(self, space_id: str) -> Space | None:
        """The space, or ``None`` when it does not exist or *space_id* is malformed."""

    def get_many(self, space_ids: Iterable[str]) -> dict[str, Space]:
        """The existing spaces among *space_ids*, keyed by ID.

        The default calls :meth:`get` per ID; a database store can batch it.
        """
        found: dict[str, Space] = {}
        for space_id in dict.fromkeys(space_ids):
            space = self.get(space_id)
            if space is not None:
                found[space_id] = space
        return found

    @abstractmethod
    def list_owned_page(
        self,
        owner_id: str,
        *,
        limit: int,
        after: str | None = None,
        owner_registration: str | None = None,
    ) -> tuple[list[Space], str | None]:
        """One page of the spaces *owner_id* owns, in an order the store keeps stable.

        Only spaces created with *owner_registration* count as that owner's.

        Each page must cost bounded work, whatever the owner's count (an ordered index,
        not a scan of every space they own).

        :param limit: The most spaces to return, 1 to :data:`MAX_OWNED_PAGE_SIZE`.
        :param after: The previous page's cursor (opaque to callers), or ``None`` to start.
        :returns: The page and the cursor of the next one, or ``None`` after the last.
            A page can hold fewer than *limit* spaces, or none, and still continue.
            Deleting spaces already returned does not move the cursor.
        """

    def iter_owned(
        self, owner_id: str, *, owner_registration: str | None = None
    ) -> Iterator[Space]:
        """Every space *owner_id* owns, read one page at a time as the caller goes.

        For work that visits them all, such as deleting an account, without holding the
        whole list; requests page instead.
        """
        cursor: str | None = None
        while True:
            page, cursor = self.list_owned_page(
                owner_id,
                limit=MAX_OWNED_PAGE_SIZE,
                after=cursor,
                owner_registration=owner_registration,
            )
            yield from page
            if cursor is None:
                return

    def owns_any(self, owner_id: str, *, owner_registration: str | None = None) -> bool:
        """Whether *owner_id* still owns a space, for registering a deleted username again.

        Bounded per call: pages that hold no live space (stale index entries) are passed
        over up to :data:`OWNS_ANY_PAGES`; past that it answers ``True`` and a later call
        goes on, as an implementation that repairs its index as it reads (the local store
        does) gets closer each time.
        """
        cursor: str | None = None
        for _ in range(OWNS_ANY_PAGES):
            page, cursor = self.list_owned_page(
                owner_id, limit=1, after=cursor, owner_registration=owner_registration
            )
            if page:
                return True
            if cursor is None:
                return False
        return True

    @abstractmethod
    def rename(self, space_id: str, name: str) -> Space | None:
        """Rename a space; ``None`` when it does not exist. A rename to the name the store holds
        changes nothing and answers the space as stored."""

    @abstractmethod
    def delete(self, space_id: str) -> bool:
        """Delete a space with every file in its scope.

        Writes and renames racing it fail (``NotFound``, or ``None`` from
        :meth:`rename`) rather than leave files of the deleted space behind.

        :returns: ``True`` when it existed.
        """

    @abstractmethod
    def space_files(self, space_id: str) -> SpaceFiles:
        """The file scope of an existing space."""

    def template_id(self, space_id: str) -> str:
        """The ID of the space's ``code/`` scope, which a template grant names and a template
        link carries. The default is the space's own ID; a store backed by folder permissions
        uses the ``code/`` folder's, so a grant is read on that folder alone."""
        return space_id

    def template_files(self, template_id: str) -> SpaceFiles | None:
        """The ``code/`` scope a template ID names, opened without reading anything outside it
        (not the space's metadata), or ``None`` when the ID is malformed or unknown."""
        if not is_space_id(template_id):
            return None
        try:
            return PrefixedFiles(self.space_files(template_id), "code")
        except NotFound:
            return None

    @abstractmethod
    def user_files(self, user_id: str, *, owner_registration: str | None = None) -> SpaceFiles:
        """One user's own file scope, one per account registration: their shelf, and a folder
        per space they worked on (``spaces/<space id>/``: their drafts, records of its
        viewer collections and space session). Only that user's requests read it, so a store
        backed by folder permissions puts it where only they have access and grants nothing
        on it to anyone else, the space's owner included."""

    @abstractmethod
    def delete_user_files(self, user_id: str, *, owner_registration: str | None = None) -> None:
        """Delete every file in one user's scope, as when their account is deleted."""

    def close(self) -> None:  # noqa: B027 — optional hook; the default opens nothing
        """Release what the store opened, such as pools or worker threads, at shutdown.

        The default opens nothing, so there is nothing to release.
        """
