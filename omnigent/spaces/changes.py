"""A space's change log: which collections its data writes moved, by wall-clock bucket.

Each store root a data read or write goes through keeps create-only entries under
``<root>/.changes/<bucket>/``. A bucket is a 10 s wall-clock window and holds at most
:data:`CHANGE_PER_BUCKET` entries, numbered from 1; an entry names the collection a write
moved. A write notes its entry after its revision commits, so a reader never moves past a
note whose write is still pending. A crash between the commit and the note leaves the change
to the periodic re-read. A write finds the end of its own bucket with a fixed number of
probes, so its cost does not grow with the history.

A reader asks "what moved since my cursor?". It reads the buckets from its cursor (less
:data:`CHANGE_LAG_BUCKETS`, so writes stamped with a slightly late clock are seen again) up to
the current bucket, and answers with the collection names. Each read examines a bounded number
of entries; a cursor further behind than :data:`CHANGE_RETENTION_BUCKETS`, or a read that
would examine more than :data:`CHANGE_PAGE` entries, gets ``resync``.

Entries are not removed, so the log grows with writes, as revisions already do.
"""

from __future__ import annotations

import posixpath
import re
import time
from dataclasses import dataclass, field
from typing import Final

from omnigent.stores.space_store import Conflict, CorruptData, NotFound, SpaceFiles

__all__ = [
    "CHANGE_PAGE",
    "CHANGE_PER_BUCKET",
    "CHANGE_RETENTION_BUCKETS",
    "CURSOR_PREFIX_V2",
    "CURSOR_PREFIX_V3",
    "ChangeBatch",
    "ChangeEntry",
    "ChangeLog",
    "decode_cursor",
    "encode_cursor",
]

CHANGE_BUCKET_SECONDS: Final = 10
# Entries one bucket holds; a write that finds its bucket full takes the next bucket.
CHANGE_PER_BUCKET: Final = 1024
# Buckets before the cursor's that every read re-checks, for clock skew and late commits.
CHANGE_LAG_BUCKETS: Final = 1
# A cursor further behind than this many buckets gets resync.
CHANGE_RETENTION_BUCKETS: Final = 60
# Entries one read may examine; more gets resync.
CHANGE_PAGE: Final = 500
_APPEND_ATTEMPTS: Final = 16
# Polling cursors (``data.v1.changes``) keep the v2 prefix. The v3 prefix is for the push socket,
# whose snapshots need the record IDs and versions that v3 change entries carry.
CURSOR_PREFIX_V2: Final = "c2"
CURSOR_PREFIX_V3: Final = "c3"
_CURSOR_PREFIXES: Final = (CURSOR_PREFIX_V2, CURSOR_PREFIX_V3)
_DECIMAL: Final = re.compile(r"[0-9]{1,12}")


def _wall_clock() -> float:
    return time.time()


@dataclass(frozen=True)
class ChangeEntry:
    """One noted write. ``id`` and ``version`` are ``None`` for entries noted before v3.

    :param collection: The collection the write moved.
    :param id: The record the write changed, when the entry names it.
    :param version: The record's version token after the write.
    :param deleted: Whether the write deleted the record.
    """

    collection: str
    id: str | None = None
    version: str | None = None
    deleted: bool = False


@dataclass(frozen=True)
class ChangeBatch:
    """What a reader learned from one log.

    :param collections: Names the writes in the re-checked buckets moved.
    :param last: The bucket the reader has now read through; its next cursor.
    :param more: Always ``False``; kept so the answer's shape stays the same.
    :param resync: The reader is too far behind, or examined too much. ``last`` is the current
        bucket; the reader must re-read everything, which covers every write before it.
    :param entries: The noted writes the reader read, in log order.
    """

    collections: frozenset[str]
    last: int
    more: bool
    resync: bool
    entries: tuple[ChangeEntry, ...] = field(default=())


class ChangeLog:
    """The bucketed change log of one store root (see the module docstring)."""

    def __init__(self, files: SpaceFiles, root: str) -> None:
        self._files = files
        self._root = root

    @staticmethod
    def current_bucket() -> int:
        return int(_wall_clock() // CHANGE_BUCKET_SECONDS)

    def _path(self, bucket: int, slot: int) -> str:
        return f"{self._root}/.changes/{bucket:012d}/{slot:05d}.json"

    def _present(self, bucket: int, slot: int) -> bool:
        try:
            self._files.read_json(self._path(bucket, slot))
        except NotFound:
            return False
        return True

    def _entry_at(self, bucket: int, slot: int) -> ChangeEntry:
        raw = self._files.read_json(self._path(bucket, slot))
        collection = raw.get("collection")
        if not isinstance(collection, str) or not collection:
            raise CorruptData(f"change {bucket}/{slot} is damaged", collection=None)
        record_id = raw.get("id")
        version = raw.get("version")
        return ChangeEntry(
            collection,
            id=record_id if isinstance(record_id, str) else None,
            version=version if isinstance(version, str) else None,
            deleted=raw.get("deleted") is True,
        )

    def _end(self, bucket: int) -> int:
        """How many entries the bucket holds: a fixed ``log2(CHANGE_PER_BUCKET)`` probes."""
        if not self._present(bucket, 1):
            return 0
        low, high = 1, CHANGE_PER_BUCKET + 1
        while high - low > 1:
            middle = (low + high) // 2
            if self._present(bucket, middle):
                low = middle
            else:
                high = middle
        return low

    def note(
        self,
        collection: str,
        *,
        record_id: str | None = None,
        version: str | None = None,
        deleted: bool = False,
    ) -> None:
        """Append an entry naming *collection* to the current bucket (or the next one, if full).

        With *record_id* and *version* the entry also names the record and its new version.
        """
        payload: dict[str, object] = {"collection": collection}
        if record_id is not None and version is not None:
            payload.update(id=record_id, version=version, deleted=deleted)
        bucket = self.current_bucket()
        for _attempt in range(_APPEND_ATTEMPTS):
            end = self._end(bucket)
            if end >= CHANGE_PER_BUCKET:
                bucket += 1
                continue
            path = self._path(bucket, end + 1)
            try:
                self._files.mkdirs(posixpath.dirname(path))
                self._files.create_json(path, payload)
                return
            except Conflict:
                # Another writer took the slot after the end was found; find the new end.
                continue
        raise Conflict("change log is busy; retry shortly", reason="concurrent_write")

    def read(self, after: int) -> ChangeBatch:
        """The collections moved since bucket *after*, re-checking the lag buckets before it."""
        now = self.current_bucket()
        if after > now + 1 or now - after > CHANGE_RETENTION_BUCKETS:
            return ChangeBatch(frozenset(), now, more=False, resync=True)
        names: set[str] = set()
        entries: list[ChangeEntry] = []
        examined = 0
        # Up to now + 1: a writer whose clock is ahead, or whose bucket filled, may write there.
        for bucket in range(max(after - CHANGE_LAG_BUCKETS, 0), now + 2):
            end = self._end(bucket)
            examined += end
            if examined > CHANGE_PAGE:
                return ChangeBatch(frozenset(), now, more=False, resync=True)
            for slot in range(1, end + 1):
                entry = self._entry_at(bucket, slot)
                names.add(entry.collection)
                entries.append(entry)
        return ChangeBatch(frozenset(names), now, more=False, resync=False, entries=tuple(entries))


def encode_cursor(
    space_id: str, shared: int, viewer: int, *, prefix: str = CURSOR_PREFIX_V2
) -> str:
    """The opaque cursor a change read answers with: the buckets both scopes were read through."""
    return f"{prefix}.{space_id}.{shared}.{viewer}"


def decode_cursor(cursor: object, space_id: str) -> tuple[int, int] | None:
    """The buckets a cursor holds, or ``None`` when it is not one this space issued.

    A cursor from another space, or a malformed one, is answered with ``resync``.
    """
    if not isinstance(cursor, str) or len(cursor) > 256:
        return None
    parts = cursor.split(".")
    if len(parts) != 4 or parts[0] not in _CURSOR_PREFIXES or parts[1] != space_id:
        return None
    if _DECIMAL.fullmatch(parts[2]) is None or _DECIMAL.fullmatch(parts[3]) is None:
        return None
    return int(parts[2]), int(parts[3])
