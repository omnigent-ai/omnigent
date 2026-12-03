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
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MAX_FILE_BYTES",
    "MAX_OWNED_PAGE_SIZE",
    "MAX_SPACE_NAME_CHARS",
    "OWNS_ANY_PAGES",
    "SPACE_ID_PATTERN",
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


class SpaceFiles(ABC):
    """Create-only JSON files in one scope (a space's, or one user's shelf).

    There is no overwrite: the document store derives every change as a new
    file, so implementations only need an atomic create. Deleting is optional
    (:meth:`delete_tree`); it lets the document store give a deleted record's
    capacity back, and without it a collection's record IDs are used up for good.
    """

    #: Whether :meth:`delete_tree` is implemented.
    supports_delete: bool = False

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

    def create_json(self, path: str, value: dict) -> None:
        self._inner.create_json(self._path(path), value)

    def list_paths(self, path: str) -> list[str]:
        return self._inner.list_paths(self._path(path))

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        return self._inner.list_page(self._path(path), after=after, limit=limit)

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
        """Rename a space; ``None`` when it does not exist."""

    @abstractmethod
    def delete(self, space_id: str) -> bool:
        """Delete a space with every file in its scope.

        Writes and renames racing it fail (``NotFound``, or ``None`` from
        :meth:`rename`) rather than leave files of the deleted space behind.

        :returns: ``True`` when it existed.
        """

    #: Whether :meth:`trash` keeps a space restorable (see :meth:`restore`). A store that
    #: leaves this ``False`` deletes outright, and the service then offers no undo.
    supports_restore: bool = False

    def trash(self, space_id: str, *, keep_until: float) -> bool:
        """Take a space out of the live set, as :meth:`delete` does, but keep it restorable
        until the epoch second *keep_until*. Its files, and the sharing the access rules keep
        for it, stay until :meth:`purge_trash` removes it.

        The default deletes it outright: a store without restore has nothing to keep.

        :returns: ``True`` when it existed.
        """
        del keep_until
        return self.delete(space_id)

    def trashed(self, space_id: str) -> Space | None:
        """The space while it is trashed and its window has not passed, else ``None``."""
        del space_id
        return None

    def restore(self, space_id: str) -> Space | None:
        """Bring a trashed space back to the live set, with its files, as it was when
        trashed; ``None`` when it is not restorable (never trashed, or its window passed)."""
        del space_id
        return None

    def retained(self, space_id: str) -> bool:
        """Whether the space's files are still kept for a restore, whether or not its window
        is open. Only a space past its window and purged is gone."""
        del space_id
        return False

    def owns_trashed(self, owner_id: str, *, owner_registration: str | None = None) -> bool:
        """Whether *owner_id* has a space in its restore window, which still belongs to them."""
        del owner_id, owner_registration
        return False

    def purge_trash(
        self,
        *,
        now: float,
        before_purge: Callable[[str], None] | None = None,
        limit: int = 8,
    ) -> list[Space]:
        """Permanently remove up to *limit* trashed spaces whose window passed by *now*.

        *before_purge* runs for each space first, to drop the sharing kept for it; if it
        raises, that space is kept and tried again on a later call.

        :returns: The spaces removed, as they were trashed.
        """
        del now, before_purge, limit
        return []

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
