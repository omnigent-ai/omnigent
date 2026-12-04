"""File store — manages file metadata."""

from __future__ import annotations

import builtins
from abc import ABC, abstractmethod
from typing import Any

from omnigent.entities import PagedList, StoredFile


class FileStore(ABC):
    """
    Abstract base for file metadata persistence.

    Tracks file metadata (filename, size, content type). Binary
    content is managed separately by :class:`ArtifactStore`.

    All methods accept an optional ``session_id`` to scope
    operations to a specific session. New callers should pass a
    session id. ``None`` exists only for historical unscoped rows
    and low-level tests. When set, ``create`` stamps the file with
    session ownership, ``get`` and ``delete`` verify ownership, and
    ``list`` filters to that session's files only.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the file store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///files.db"``.
        """
        self.storage_location = storage_location

    @abstractmethod
    def create(
        self,
        filename: str,
        bytes: int,
        content_type: str | None = None,
        session_id: str | None = None,
        file_id: str | None = None,
        blob_key: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> StoredFile:
        """
        Record a new file. Generates a unique file_id unless given one.

        :param filename: Original filename,
            e.g. ``"report.pdf"``.
        :param bytes: File size in bytes.
        :param content_type: MIME type of the file,
            e.g. ``"application/pdf"``.
        :param session_id: Owning session/conversation id. When
            set, the file is session-scoped; ``None`` for global.
        :param file_id: Caller-chosen id for the new row. A fork
            pre-allocates ids so the copied conversation items can
            reference the copies it creates afterwards. ``None``
            (default) generates a fresh id.
        :param blob_key: Artifact-store key for the row's bytes. A fork
            copy passes the source row's blob so it shares the bytes
            instead of duplicating them; ``None`` (default) points the
            row at its own ``file_id`` (an independent blob).
        :param source_metadata: Optional opaque JSON-able dict of
            metadata about the original upload before any server-side
            transform (e.g. ``{"width", "height"}`` for a downscaled
            image), or ``None`` when there is nothing to record.
        :returns: The newly created :class:`StoredFile`.
        """
        ...

    @abstractmethod
    def is_blob_key_orphaned(self, blob_key: str) -> bool:
        """
        Whether no file row references *blob_key* any more.

        A blob is shared when a fork copies a file row without copying its
        bytes, so the artifact-store blob must only be deleted once the last
        referencing row is gone. Callers delete the row first, then consult
        this before removing the blob.

        :param blob_key: The artifact-store key to test.
        :returns: ``True`` when the blob has no remaining referrers and is
            safe to delete.
        """
        ...

    @abstractmethod
    def get(
        self,
        file_id: str,
        session_id: str | None = None,
    ) -> StoredFile | None:
        """
        Return the file metadata, or ``None`` if not found.

        When ``session_id`` is set, only returns the file if it
        belongs to that session.

        :param file_id: Unique file identifier,
            e.g. ``"file_abc123"``.
        :param session_id: If set, verify the file belongs to
            this session. ``None`` returns any file.
        :returns: The :class:`StoredFile` if found (and owned
            when session_id is set), otherwise ``None``.
        """
        ...

    @abstractmethod
    def list(
        self,
        session_id: str,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
        include_unscoped: bool = False,
    ) -> PagedList[StoredFile]:
        """
        List a session's files with cursor-based pagination.

        Always scoped to a session — there is no cross-session
        listing (files are only ever surfaced per session).

        :param session_id: Owning session whose files to list.
        :param limit: Maximum number of files to return.
        :param after: Cursor file ID for forward pagination.
        :param before: Cursor file ID for backward pagination.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param include_unscoped: When ``True``, also return files
            with ``session_id IS NULL`` (global/unscoped files).
        :returns: A :class:`PagedList` of :class:`StoredFile`.
        """
        ...

    def list_by_metadata(
        self,
        key: str,
        value: str,
        limit: int = 200,
        *,
        containing: builtins.list[str] | None = None,
        excluding: builtins.list[str] | None = None,
        after: str | None = None,
    ) -> builtins.list[StoredFile]:
        """
        Return unscoped files whose ``source_metadata[key] == value``, newest first.

        Project files carry no session; their project is recorded in
        ``source_metadata`` (see ``omnigent.server.project_files``).

        :param key: Metadata key, e.g. ``"ticket_project_id"``.
        :param value: Exact string value to match.
        :param limit: Maximum number of rows.
        :param containing: JSON fragments every row's metadata text must contain, e.g.
            ``['"library": true']``, so the limit applies after narrowing. Callers confirm
            the exact meaning on the decoded metadata.
        :param excluding: JSON fragments no row's metadata text may contain.
        :param after: A file id; only files after it in this order, to read the next page.
        :returns: Matching files.
        """
        raise NotImplementedError

    def update_metadata(
        self,
        file_id: str,
        *,
        source_metadata: dict[str, Any],
        filename: str | None = None,
    ) -> StoredFile | None:
        """
        Replace a file row's metadata, and its filename when given, keeping its bytes.

        :param file_id: The row to update.
        :param source_metadata: Replacement metadata dict.
        :param filename: New filename, or ``None`` to keep it.
        :returns: The updated file, or ``None`` when no such row exists.
        """
        raise NotImplementedError

    def replace_content(
        self,
        file_id: str,
        *,
        blob_key: str,
        bytes: int,
        content_type: str | None,
        filename: str,
        source_metadata: dict[str, Any] | None,
    ) -> StoredFile | None:
        """
        Point an existing file row at new bytes, keeping its id.

        :param file_id: The row to update.
        :param blob_key: Artifact-store key already holding the new bytes.
        :param bytes: New size in bytes.
        :param content_type: New MIME type.
        :param filename: New original filename.
        :param source_metadata: Replacement metadata dict.
        :returns: The updated file, or ``None`` when no such row exists.
        """
        raise NotImplementedError

    @abstractmethod
    def delete(
        self,
        file_id: str,
        session_id: str | None = None,
    ) -> bool:
        """
        Delete file metadata.

        When ``session_id`` is set, only deletes if the file
        belongs to that session. Returns ``False`` if not found
        or not owned.

        :param file_id: Unique file identifier.
        :param session_id: If set, verify ownership before
            deleting. ``None`` deletes any file.
        :returns: ``True`` if deleted, ``False`` otherwise.
        """
        ...

    @abstractmethod
    def delete_all_for_session(self, session_id: str) -> builtins.list[str]:
        """
        Delete all file metadata for a session.

        Returns only the artifact-store keys that became **orphaned** by the
        deletion (no surviving row references them), so the caller cleans up
        exactly those bytes. A blob still shared by a fork in another session
        is not returned and therefore survives.

        :param session_id: Owning session/conversation id.
        :returns: The now-orphaned artifact-store keys to clean up.
        """
        ...

    @abstractmethod
    def delete_session_files_batch(
        self, session_id: str, *, limit: int
    ) -> tuple[int, builtins.list[str]]:
        """
        Delete up to *limit* of a session's file rows, oldest first, in one transaction.

        Call again until fewer than *limit* rows are deleted. The returned blob
        keys may still be shared, e.g. by a fork: once the session has no rows
        left, check each with :meth:`is_blob_key_orphaned` before deleting it,
        so the checks never scan the session's own remaining rows.

        :param session_id: Owning session/conversation id.
        :param limit: Most rows to delete, e.g. ``100``.
        :returns: The number of rows deleted and their blob keys.
        """
        ...
