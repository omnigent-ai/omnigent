"""A space's change sequence: which collections its data writes moved, in order.

Each store root a data read or write goes through keeps one create-only sequence under
``<root>/.changes/``. Entry ``N`` names the collection that the N-th write moved. Readers
ask "what moved since my cursor?" and get the collection names back, so a client re-reads
only what changed. The sequence lives in the store's files, not in process memory, so any
replica answers for a write made on another one.

Writes note their entry first, under the record's lock, and the revision commits after it.
A crash in between leaves a change nobody made, which costs one extra read, and never a
commit that no reader can learn of. Concurrent writers take the next free number, as the
collection's order does (see :mod:`omnigent.spaces.documents`).

Retention is a window on what a reader can be sent, not a deletion: a cursor further behind
than :data:`CHANGE_RETENTION` entries gets ``resync``, and the reader re-reads everything.
Entries are not removed, because a reader finds the end of the sequence by probing for
entries that exist (numbering has no gaps), and a removed prefix would look like an empty
sequence.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Final

from omnigent.stores.space_store import Conflict, CorruptData, NotFound, SpaceFiles

__all__ = [
    "CHANGE_PAGE",
    "CHANGE_RETENTION",
    "ChangeBatch",
    "ChangeLog",
    "decode_cursor",
    "encode_cursor",
]

# Entries per directory of a sequence.
CHANGE_PER_SEGMENT: Final = 1000
# Entries one read returns; a reader with more behind it is told ``more``.
CHANGE_PAGE: Final = 500
# A reader this many entries behind (or more) is told to resync rather than read them.
CHANGE_RETENTION: Final = 2000
_APPEND_ATTEMPTS: Final = 16
_CURSOR_PREFIX: Final = "c1"


@dataclass(frozen=True)
class ChangeBatch:
    """What a reader learned from one sequence.

    :param collections: Names the writes after the reader's cursor moved, up to ``last``.
    :param last: The sequence number the reader has now seen through.
    :param more: Entries follow ``last``; read again from it.
    :param resync: The reader is too far behind to be sent names. ``last`` is the current
        end; the reader must re-read everything, which covers every write before it.
    """

    collections: frozenset[str]
    last: int
    more: bool
    resync: bool


class ChangeLog:
    """The create-only change sequence of one store root (see the module docstring)."""

    def __init__(self, files: SpaceFiles, root: str) -> None:
        self._files = files
        self._root = root

    def _path(self, number: int) -> str:
        segment = (number - 1) // CHANGE_PER_SEGMENT + 1
        return f"{self._root}/.changes/s{segment:08d}/{number:08d}.json"

    def _present(self, number: int) -> bool:
        try:
            self._files.read_json(self._path(number))
        except NotFound:
            return False
        return True

    def _collection_at(self, number: int) -> str | None:
        try:
            raw = self._files.read_json(self._path(number))
        except NotFound:
            return None
        collection = raw.get("collection")
        if not isinstance(collection, str) or not collection:
            raise CorruptData(f"change {number} is damaged", collection=None)
        return collection

    def end(self, known: int = 0) -> int:
        """The last entry's number (0 when there are none), given that entries 1..*known*
        exist. Probes 1, 2, 4, ... then bisects, so it costs about ``2 * log2(entries)`` reads."""
        low = known
        high = low + 1
        while self._present(high):
            low, high = high, high * 2
        while high - low > 1:
            middle = (low + high) // 2
            if self._present(middle):
                low = middle
            else:
                high = middle
        return low

    def note(self, collection: str) -> None:
        """Append an entry naming *collection*; a writer that loses a slot takes the next."""
        end = self.end()
        for _attempt in range(_APPEND_ATTEMPTS):
            path = self._path(end + 1)
            try:
                self._files.mkdirs(posixpath.dirname(path))
                self._files.create_json(path, {"collection": collection})
                return
            except Conflict:
                # The entry after *end* exists now, so the end is at least that far.
                end = max(end + 1, self.end(known=end + 1))
            except NotFound:
                # The space this scope belongs to was deleted while it was written.
                raise
        raise Conflict("change log is busy; retry shortly", reason="concurrent_write")

    def read(self, after: int) -> ChangeBatch:
        """The collections moved by entries ``after + 1`` onwards, up to one page.

        Costs one read when nothing has moved, which is the common case for a reader that
        polls.
        """
        if not self._present(after + 1):
            # Entries are never removed, so a position whose entry is missing lies past the end.
            if after > 0 and not self._present(after):
                return ChangeBatch(frozenset(), self.end(), more=False, resync=True)
            return ChangeBatch(frozenset(), after, more=False, resync=False)
        if self._present(after + CHANGE_RETENTION):
            return ChangeBatch(
                frozenset(), self.end(known=after + CHANGE_RETENTION), more=False, resync=True
            )
        names: set[str] = set()
        number = after
        while number - after < CHANGE_PAGE:
            collection = self._collection_at(number + 1)
            if collection is None:
                return ChangeBatch(frozenset(names), number, more=False, resync=False)
            names.add(collection)
            number += 1
        return ChangeBatch(frozenset(names), number, more=self._present(number + 1), resync=False)


def encode_cursor(space_id: str, shared: int, viewer: int) -> str:
    """The opaque cursor a change read answers with: the positions of both scopes' sequences."""
    return f"{_CURSOR_PREFIX}.{space_id}.{shared}.{viewer}"


def decode_cursor(cursor: object, space_id: str) -> tuple[int, int] | None:
    """The positions a cursor holds, or ``None`` when it is not one this space issued.

    A cursor from another space, or a malformed one, is answered with ``resync``.
    """
    if not isinstance(cursor, str) or len(cursor) > 256:
        return None
    parts = cursor.split(".")
    if len(parts) != 4 or parts[0] != _CURSOR_PREFIX or parts[1] != space_id:
        return None
    try:
        shared, viewer = int(parts[2]), int(parts[3])
    except ValueError:
        return None
    if shared < 0 or viewer < 0 or not parts[2].isdigit() or not parts[3].isdigit():
        return None
    return shared, viewer
