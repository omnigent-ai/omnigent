"""The owner's in-memory cache of space files.

A process that owns a space serves its reads from memory and commits its writes through this
cache. Checked reads populate the cache; writes invalidate affected entries, and max-age expiry
bounds missed-write staleness. Entries are evicted least-recently-used under a byte budget.

Every invalidation bumps the space's epoch. A read captures the epoch before it reaches the
store and fills the cache only if the epoch has not moved since, so a slow read cannot restore
state that a write has superseded.

An entry older than the max age is a miss, so a write this process never saw is picked up within
that time. Expiry is checked on read only: there are no timers and no background refresh.

Read-only access checks stay with the caller: the cache holds only what the caller's checked
reads returned.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Final, NamedTuple

from omnigent.stores.space_store import (
    BatchResult,
    InvalidInput,
    NotFound,
    SpaceFiles,
    validate_relative_path,
)
from omnigent.stores.space_store.group_commit import GroupCommit

__all__ = [
    "DEFAULT_MAX_AGE_SECONDS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_PER_SPACE_BYTES",
    "CachedSpaceFiles",
    "SpaceCache",
]

DEFAULT_MAX_BYTES: Final = 2 * 1024**3
DEFAULT_PER_SPACE_BYTES: Final = 256 * 1024**2
# An entry older than this is a miss, so a write the owner did not see is seen within this time.
DEFAULT_MAX_AGE_SECONDS: Final = 60.0

_FILE: Final = "f"
_LISTING: Final = "l"
_MISS: Final = object()
# A file the store reported missing. Valid until this owner creates the file or the entry expires.
_ABSENT: Final = object()
# An entry's bookkeeping beyond its key and value: its row in the LRU and per-space indexes and
# the tuple holding its size, epoch and fill times. A generous constant, so budgets hold.
_ENTRY_OVERHEAD_BYTES: Final = 512

# (space ID, scope, directory, kind, name). A listing uses kind "l" and an empty name.
EntryKey = tuple[str, str, str, str, str]


def _record_key(space_id: str) -> EntryKey:
    """The space's record shares the space's entries, so dropping the space drops it too."""
    return (space_id, "", "", "m", "")


def _checked(path: str) -> str:
    """The path, once it passes the :class:`SpaceFiles` path contract. Nothing is rewritten, so
    a path the store would refuse is refused here too, before any lookup."""
    validate_relative_path(path)
    return path


def _split(path: str) -> tuple[str, str]:
    directory, _, name = path.rpartition("/")
    return directory, name


def _ancestors(path: str) -> list[str]:
    """The root and every directory above *path*: the ones a mkdir of *path* changes."""
    parts = path.split("/") if path else []
    return [""] + ["/".join(parts[:end]) for end in range(1, len(parts))]


def _size_of(value: object) -> int:
    """The retained size of a cached value: files are held as the bytes they were read from
    and listings as tuples of names, so their size is measured, not estimated from a nested
    structure."""
    if isinstance(value, tuple):
        return sys.getsizeof(value) + sum(sys.getsizeof(name) for name in value)
    if isinstance(value, bytes):
        return sys.getsizeof(value)
    return 0  # a shared marker, such as a cached absence


def _drop_weight(scope: str, path: str) -> int:
    """The retained weight of one scoped drop, charged to the budgets like an entry."""
    return (
        sys.getsizeof((scope, path))
        + sys.getsizeof(scope)
        + sys.getsizeof(path)
        + _DROP_OVERHEAD_BYTES
    )


def _weight(key: EntryKey, value: object) -> int:
    """The retained weight of an entry: its key strings, its value and its bookkeeping."""
    key_bytes = sys.getsizeof(key) + sum(sys.getsizeof(part) for part in key)
    return key_bytes + _ENTRY_OVERHEAD_BYTES + _size_of(value)


# A space keeps at most this many scoped drops; beyond it the whole space is dropped instead.
_MAX_SCOPED_DROPS: Final = 1024
# A scoped drop's bookkeeping beyond its scope and path: its row in the space's table and clock.
_DROP_OVERHEAD_BYTES: Final = 200
# Entries a cache-wide or whole-space drop frees per step, letting other threads run between.
_RELEASE_CHUNK: Final = 1024


def _covering_paths(directory: str, kind: str, name: str) -> list[str]:
    """The paths whose scoped drops reach an entry: its directory, each ancestor, and its file."""
    paths = [*_ancestors(directory), directory]
    if kind == _FILE:
        paths.append(f"{directory}/{name}" if directory else name)
    return paths


class _Fill(NamedTuple):
    """Taken before a store read whose result may be cached: the space's epoch and when the read
    started. A result is accepted only if the epoch is unchanged and it is still within the max
    age, so a read that paused past the max age cannot seed the cache with an old value."""

    epoch: int
    started: float


def _held_spaces(held: threading.local) -> dict[str, int]:
    spaces: dict[str, int] | None = getattr(held, "spaces", None)
    if spaces is None:
        spaces = held.spaces = {}
    return spaces


def _monotonic() -> float:
    # Looked up at call time, so a patched ``time.monotonic`` takes effect in every cache.
    return time.monotonic()


def _encoded(value: dict) -> bytes | None:
    """*value* as the bytes the cache holds, or ``None`` if it cannot be encoded (it is then not
    cached). Bytes are immutable and their size is exact, and each hit decodes a fresh object,
    so no caller can change what the cache holds."""
    try:
        return json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None


def _decoded(held: bytes) -> Any:
    return json.loads(held)


def _release(detached: list[Any]) -> None:
    """Free detached cache tables a bounded number of entries at a time, outside the lock."""
    while detached:
        table = detached.pop()
        while table:
            for _ in range(min(_RELEASE_CHUNK, len(table))):
                _key, value = table.popitem()
                if isinstance(value, OrderedDict):
                    detached.append(value)
            time.sleep(0)  # let other threads take the interpreter between chunks


class SpaceCache:
    """Bounded, in-memory file cache shared by one process's spaces.

    :param max_bytes: Total bytes of cached entries.
    :param per_space_bytes: Bytes one space may hold; a space over it evicts its own oldest
        entries first, so one large space cannot push out every other.
    :param commit: Group commit for writes; a new one by default.
    :param max_age_seconds: How long an entry may be served after it was filled. An older entry is
        a miss, and the next read refills it through the store's checked read.
    :param clock: Monotonic seconds, for tests; ``time.monotonic`` by default.
    """

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        per_space_bytes: int = DEFAULT_PER_SPACE_BYTES,
        commit: GroupCommit | None = None,
        max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be positive")
        self._max_bytes = max_bytes
        self._per_space_bytes = per_space_bytes
        self._max_age = max_age_seconds
        self._now: Callable[[], float] = clock if clock is not None else _monotonic
        self.commit = commit if commit is not None else GroupCommit()
        self._lock = threading.RLock()
        # Insertion order is LRU order, globally and per space.
        # (size, value, epoch, logical fill order, fill time on the cache clock).
        self._entries: OrderedDict[EntryKey, tuple[int, object, int, int, float]] = OrderedDict()
        self._space_entries: dict[str, OrderedDict[EntryKey, int]] = {}
        # One counter feeds every epoch, so a retired space never reuses an epoch a fill holds.
        self._epochs: dict[str, int] = {}
        self._epoch_counter = 0
        # Scoped drops (a delete of a path) per space: (scope, path) -> the clock when it ran.
        # An entry is stale when a drop covering it ran after the entry was filled. A drop costs
        # one dictionary write, whatever the number of cached entries.
        self._drops: dict[str, dict[tuple[str, str], int]] = {}
        # The bytes each space's scoped drops weigh, counted in its share and the total too.
        self._drop_bytes: dict[str, int] = {}
        # Whole-space drops whose older entries are still being evicted: space -> the clock
        # when it ran. One per space holding entries, and gone once they are evicted.
        self._space_drops: dict[str, int] = {}
        self._clock = 0
        # The cache epoch (see :meth:`set_epoch`); 0 until the owner turns the cache on.
        self._epoch_value = 0
        self._filling: dict[str, int] = {}
        # Per thread: the spaces whose store lock it holds, with the depth of each.
        self._held = threading.local()
        self._bytes = 0
        self._space_bytes: dict[str, int] = {}

    @contextlib.contextmanager
    def holding(self, space_id: str) -> Iterator[None]:
        """Mark this thread as holding *space_id*'s store lock, so its reads go to the store."""
        spaces = _held_spaces(self._held)
        spaces[space_id] = spaces.get(space_id, 0) + 1
        try:
            yield
        finally:
            remaining = spaces[space_id] - 1
            if remaining > 0:
                spaces[space_id] = remaining
            else:
                del spaces[space_id]

    def holds_lock(self, space_id: str) -> bool:
        """Whether the calling thread holds *space_id*'s store lock."""
        return _held_spaces(self._held).get(space_id, 0) > 0

    def files(self, inner: SpaceFiles, space_id: str, scope: str) -> CachedSpaceFiles:
        """*inner*, cached under the space and scope (``"shared"``, or a viewer's key)."""
        return CachedSpaceFiles(inner, self, space_id, scope)

    def holds_or_filling(self, space_id: str) -> bool:
        """Whether entries are cached for *space_id* or being filled. Lock-free membership."""
        return space_id in self._space_entries or space_id in self._filling

    def begin_fill(self, space_id: str) -> _Fill:
        """Take the fill token for a store read of *space_id*: call it before the read."""
        with self._lock:
            return _Fill(self._epochs.get(space_id, 0), self._now())

    @contextlib.contextmanager
    def filling(self, space_id: str) -> Iterator[None]:
        """Mark a read that may fill the cache for *space_id*, from before its epoch is read."""
        with self._lock:
            self._filling[space_id] = self._filling.get(space_id, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                remaining = self._filling[space_id] - 1
                if remaining:
                    self._filling[space_id] = remaining
                else:
                    del self._filling[space_id]
                self._retire_if_idle(space_id)

    def _bump(self, space_id: str) -> None:
        if space_id in self._space_entries or space_id in self._filling:
            self._epoch_counter += 1
            self._epochs[space_id] = self._epoch_counter
        else:
            # Nothing cached or filling: no fill can be refused by this epoch, so keep none.
            self._epochs.pop(space_id, None)

    def _retire_if_idle(self, space_id: str) -> None:
        """Forget a space's epoch and drops once nothing can hold them: no fill in flight, nothing
        cached. A fill that started before a drop is refused by its epoch, not by its drop."""
        if space_id not in self._filling and space_id not in self._space_entries:
            self._epochs.pop(space_id, None)
            self._clear_drops(space_id)
            self._space_drops.pop(space_id, None)

    def _clear_drops(self, space_id: str) -> None:
        """Forget a space's scoped drops and give their weight back to the budgets."""
        self._drops.pop(space_id, None)
        weight = self._drop_bytes.pop(space_id, 0)
        if weight:
            self._bytes -= weight
            remaining = self._space_bytes.get(space_id, 0) - weight
            if remaining > 0:
                self._space_bytes[space_id] = remaining
            else:
                self._space_bytes.pop(space_id, None)

    def _covered(self, key: EntryKey, filled_at: int) -> bool:
        """Whether a whole-space or scoped drop covering *key* ran after it was filled."""
        dropped = self._space_drops.get(key[0])
        if dropped is not None and dropped > filled_at:
            return True
        drops = self._drops.get(key[0])
        if not drops:
            return False
        for path in _covering_paths(key[2], key[3], key[4]):
            when = drops.get((key[1], path))
            if when is not None and when > filled_at:
                return True
        return False

    @property
    def epoch_value(self) -> int:
        """The cache epoch this cache serves under, read without the lock: 0 means off."""
        return self._epoch_value

    def set_epoch(self, value: int) -> None:
        """Serve under the cache epoch *value*. A change drops every cached entry.

        Entries are tagged with the epoch they were filled under, so an entry from another epoch
        can never be served, even if it survived a drop.
        """
        with self._lock:
            if value == self._epoch_value:
                return
            self._epoch_value = value
            detached = self._detach_all()
        _release(detached)

    def get(self, key: EntryKey) -> object:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return _MISS
            if item[2] != self._epoch_value or self._covered(key, item[3]):
                self._evict(key)
                return _MISS
            if self._now() - item[4] >= self._max_age:
                self._evict(key)
                return _MISS
            self._entries.move_to_end(key)
            self._space_entries[key[0]].move_to_end(key)
            return item[1]

    def put(self, key: EntryKey, value: object, fill: _Fill) -> None:
        """Cache *value* read under *fill*, unless the space was invalidated since, or the read
        started more than the max age ago."""
        space = key[0]
        size = _weight(key, value)
        with self._lock:
            if self._epochs.get(space, 0) != fill.epoch:
                return
            if self._now() - fill.started >= self._max_age:
                return
            if size > self._per_space_bytes or size > self._max_bytes:
                return
            if key in self._entries:
                self._evict(key)
            # Evict first, then look the space's index up again: evicting its last entry
            # unregisters the index, and an insert must land in the one that is registered.
            while self._space_bytes.get(space, 0) + size > self._per_space_bytes:
                order = self._space_entries.get(space)
                if not order:
                    if not self._drop_bytes.get(space):
                        break
                    self._clear_drops(space)  # no entry is left for them to cover
                    continue
                self._evict(next(iter(order)))
            while self._bytes + size > self._max_bytes and self._entries:
                self._evict(next(iter(self._entries)))
            if (
                self._space_bytes.get(space, 0) + size > self._per_space_bytes
                or self._bytes + size > self._max_bytes
            ):
                return  # the rest is drops a fill in flight still needs: not cached
            space_order = self._space_entries.setdefault(space, OrderedDict())
            self._entries[key] = (size, value, self._epoch_value, self._clock, fill.started)
            space_order[key] = size
            self._bytes += size
            self._space_bytes[space] = self._space_bytes.get(space, 0) + size

    def _evict(self, key: EntryKey) -> object:
        """Remove *key*'s entry and return its value, so a caller can free it off the lock."""
        size, value, _epoch, _filled_at, _stamp = self._entries.pop(key)
        self._bytes -= size
        space = key[0]
        order = self._space_entries.get(space)
        if order is not None:
            order.pop(key, None)
            if not order:
                del self._space_entries[space]
        remaining = self._space_bytes.get(space, 0) - size
        if remaining > 0:
            self._space_bytes[space] = remaining
        else:
            self._space_bytes.pop(space, None)
        self._retire_if_idle(space)
        return value

    def invalidate(self, space_id: str, scope: str, directory: str, name: str | None) -> None:
        """Drop one cached file (or, with no *name*, the directory's listing)."""
        with self._lock:
            self._bump(space_id)
            key = (
                (space_id, scope, directory, _LISTING, "")
                if name is None
                else (
                    space_id,
                    scope,
                    directory,
                    _FILE,
                    name,
                )
            )
            if key in self._entries:
                self._evict(key)

    def drop_subtree(self, space_id: str, scope: str, path: str) -> None:
        """Drop everything at or under *path*, and its parent's listing.

        The drop is one recorded generation, so its cost does not grow with the cached entries:
        covered entries are found and evicted lazily when a lookup reaches them.
        """
        with self._lock:
            self._bump(space_id)
            if space_id not in self._space_entries and space_id not in self._filling:
                return
            drops = self._drops.setdefault(space_id, {})
            weight = 0 if (scope, path) in drops else _drop_weight(scope, path)
            whole_space = (len(drops) >= _MAX_SCOPED_DROPS and weight) or (
                self._space_bytes.get(space_id, 0) + weight > self._per_space_bytes
            )
            if not whole_space:
                self._drop_scope(space_id, scope, path, drops, weight)
                if self._bytes <= self._max_bytes:
                    return
            # If scoped-drop bookkeeping exceeds the budget, invalidate the whole space and its
            # in-flight fills.
            dropped_at = self._mark_space_dropped(space_id)
        self._evict_dropped(space_id, dropped_at)

    def _drop_scope(
        self, space_id: str, scope: str, path: str, drops: dict[tuple[str, str], int], weight: int
    ) -> None:
        """Record a scoped drop of *path* and evict its parent's listing. Under the lock."""
        self._clock += 1
        drops[(scope, path)] = self._clock
        if weight:
            self._drop_bytes[space_id] = self._drop_bytes.get(space_id, 0) + weight
            self._space_bytes[space_id] = self._space_bytes.get(space_id, 0) + weight
            self._bytes += weight
            while self._bytes > self._max_bytes and self._entries:
                self._evict(next(iter(self._entries)))
        parent = path.rpartition("/")[0]
        listing = (space_id, scope, parent, _LISTING, "")
        if path and listing in self._entries:
            self._evict(listing)

    def drop_space(self, space_id: str) -> None:
        """Forget everything cached for a space, in every scope.

        The drop is recorded under the lock in constant time, so no entry from before it is
        served again; the entries are then evicted a bounded number at a time, each batch's
        values freed outside the lock, so a large space does not hold up other spaces' reads.
        """
        with self._lock:
            dropped_at = self._mark_space_dropped(space_id)
        self._evict_dropped(space_id, dropped_at)

    def _mark_space_dropped(self, space_id: str) -> int:
        """Refuse every entry of the space filled before now, and any fill in flight. Under the
        lock; returns the drop's clock for :meth:`_evict_dropped`."""
        self._bump(space_id)
        self._clear_drops(space_id)  # the whole-space drop covers what they did
        self._clock += 1
        if space_id in self._space_entries:
            self._space_drops[space_id] = self._clock
        return self._clock

    def _evict_dropped(self, space_id: str, dropped_at: int) -> None:
        """Evict the space's entries filled before *dropped_at*, a chunk per lock hold.

        A space's entries from before a whole-space drop are first in its order: a later fill
        is appended, and a lookup that reaches an older entry evicts it instead of moving it.
        """
        while True:
            freed: list[object] = []
            with self._lock:
                order = self._space_entries.get(space_id)
                while order and len(freed) < _RELEASE_CHUNK:
                    key = next(iter(order))
                    if self._entries[key][3] >= dropped_at:
                        break
                    freed.append(self._evict(key))
                finished = len(freed) < _RELEASE_CHUNK
                if finished and self._space_drops.get(space_id) == dropped_at:
                    del self._space_drops[space_id]
            del freed  # the values are freed here, outside the lock
            if finished:
                return
            time.sleep(0)  # let other threads take the lock and the interpreter between chunks

    def record(self, space_id: str) -> dict | None:
        """The space's cached record, as a dict, or ``None``."""
        hit = self.get(_record_key(space_id))
        return None if hit is _MISS else _decoded(hit)  # type: ignore[arg-type]

    def put_record(self, space_id: str, record: dict, fill: _Fill) -> None:
        self.put_document(_record_key(space_id), record, fill)

    def put_document(self, key: EntryKey, value: dict, fill: _Fill) -> None:
        """Cache the small JSON document *value* under *key*, such as a space's record, held as
        its encoded bytes. A file is cached as the bytes it was read from instead, so a large
        one is never encoded again."""
        encoded = _encoded(value)
        if encoded is not None:
            self.put(key, encoded, fill)

    def forget_record(self, space_id: str) -> None:
        """Drop the cached record after the space's metadata changed."""
        with self._lock:
            self._bump(space_id)
            key = _record_key(space_id)
            if key in self._entries:
                self._evict(key)

    def drop_all(self) -> None:
        """Forget every cached space, and invalidate every fill in flight.

        The entries are detached under the lock in constant time (plus one step per space with a
        fill in flight), then freed outside it a bounded number at a time, so a transition does
        not hold the lock for as long as the cache is large.
        """
        with self._lock:
            detached = self._detach_all()
        _release(detached)

    def _detach_all(self) -> list[Any]:
        """Empty the cache under the lock and hand back what it held, for :func:`_release`."""
        detached: list[Any] = [self._entries, self._space_entries]
        self._entries = OrderedDict()
        self._space_entries = {}
        self._space_bytes = {}
        self._bytes = 0
        self._drops = {}
        self._drop_bytes = {}
        self._space_drops = {}
        # Every fill runs inside :meth:`filling`, so only those spaces can hold an older epoch;
        # the counter only grows, so no new epoch equals an old one.
        self._epochs = {}
        for space_id in self._filling:
            self._epoch_counter += 1
            self._epochs[space_id] = self._epoch_counter
        return detached

    def cached_bytes(self) -> int:
        with self._lock:
            return self._bytes


class CachedSpaceFiles(SpaceFiles):
    """A :class:`SpaceFiles` whose reads are served from a :class:`SpaceCache`."""

    def __init__(self, inner: SpaceFiles, cache: SpaceCache, space_id: str, scope: str) -> None:
        self._inner = inner
        self._cache = cache
        self._space_id = space_id
        self._scope = scope
        self.batches_reads = inner.batches_reads

    def _inside_lock(self) -> bool:
        # Reads inside a store lock go to the store: a cached value may predate a write the lock
        # holder must see. The depth is per space, so every wrapper of the space agrees.
        return self._cache.holds_lock(self._space_id)

    def _key(self, directory: str, kind: str, name: str) -> EntryKey:
        return (self._space_id, self._scope, directory, kind, name)

    @property
    def supports_delete(self) -> bool:  # type: ignore[override]
        return self._inner.supports_delete

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """Within this space, each path is read like a single read: hits come from memory, and the
        misses go to the store as one batch whose results are cached. A path that breaks the path
        contract gets its own error and is never looked up. Batches that span spaces never reach
        this wrapper."""
        results: list[BatchResult | None] = [None] * len(paths)
        misses: list[int] = []
        for index, path in enumerate(paths):
            try:
                _checked(path)
            except InvalidInput as error:
                results[index] = BatchResult(error=error)
                continue
            directory, name = _split(path)
            hit = (
                None if self._inside_lock() else self._cache.get(self._key(directory, _FILE, name))
            )
            if hit is _ABSENT:
                results[index] = BatchResult(error=NotFound("Space file not found"))
            elif hit is not _MISS and hit is not None:
                results[index] = BatchResult(value=_decoded(hit))  # type: ignore[arg-type]
            else:
                misses.append(index)
        if misses:
            with self._cache.filling(self._space_id):
                fill = self._cache.begin_fill(self._space_id)
                fetched = self._inner.read_json_batch([paths[i] for i in misses])
                for index, outcome in zip(misses, fetched, strict=True):
                    results[index] = outcome
                    directory, name = _split(paths[index])
                    key = self._key(directory, _FILE, name)
                    if outcome.error is None:
                        if outcome.raw is not None:
                            self._cache.put(key, outcome.raw, fill)
                    elif isinstance(outcome.error, NotFound):
                        self._cache.put(key, _ABSENT, fill)
        return [result for result in results if result is not None]

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        """Within this space, each listing is read like a single listing: cached listings come
        from memory, and the rest go to the store as one batch whose results are cached. A path
        that breaks the path contract gets its own error. Batches that span spaces never reach
        this wrapper."""
        results: list[BatchResult | None] = [None] * len(paths)
        misses: list[int] = []
        for index, path in enumerate(paths):
            try:
                _checked(path)
            except InvalidInput as error:
                results[index] = BatchResult(error=error)
                continue
            hit = None if self._inside_lock() else self._cache.get(self._key(path, _LISTING, ""))
            if hit is not _MISS and hit is not None:
                results[index] = BatchResult(value=list(hit))  # type: ignore[call-overload]
            else:
                misses.append(index)
        if misses:
            with self._cache.filling(self._space_id):
                fill = self._cache.begin_fill(self._space_id)
                fetched = self._inner.list_paths_batch([paths[i] for i in misses])
                for index, outcome in zip(misses, fetched, strict=True):
                    results[index] = outcome
                    if outcome.error is None:
                        self._cache.put(
                            self._key(paths[index], _LISTING, ""),
                            tuple(outcome.value),
                            fill,
                        )
        return [result for result in results if result is not None]

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        with self._inner.exclusive(name) as held, self._cache.holding(self._space_id):
            yield held

    def delete_tree(self, path: str) -> None:
        path = _checked(path)
        try:
            self._inner.delete_tree(path)
        finally:
            # The inner delete can move the tree away and then raise while it cleans up.
            self._cache.drop_subtree(self._space_id, self._scope, path)

    def read_json(self, path: str) -> dict:
        path = _checked(path)
        if self._inside_lock():
            return self._inner.read_json(path)
        directory, name = _split(path)
        key = self._key(directory, _FILE, name)
        hit = self._cache.get(key)
        if hit is _ABSENT:
            raise NotFound("Space file not found")
        if hit is not _MISS:
            return _decoded(hit)  # type: ignore[arg-type]
        with self._cache.filling(self._space_id):
            fill = self._cache.begin_fill(self._space_id)
            try:
                value, raw = self._inner.read_json_raw(path)
            except NotFound:
                self._cache.put(key, _ABSENT, fill)
                raise
            if raw is not None:
                # The bytes the store validated: held as they are, never encoded again.
                self._cache.put(key, raw, fill)
            return value

    def create_json(self, path: str, value: dict) -> None:
        path = _checked(path)
        directory, name = _split(path)
        try:
            if self._inner.batches_reads:
                # A store whose calls are remote shares them in batches.
                self._cache.commit.run(lambda: self._inner.create_json(path, value))
            else:
                # A local write is cheap: joining a batch would only add its linger.
                self._inner.create_json(path, value)
        finally:
            # Drop what this path cached for the file (an absent answer, say) and for its listing,
            # even if the commit raised after it took effect. Nothing is filled: a fill would need
            # an epoch read before the commit, and a delete in between would then be cached.
            self._cache.invalidate(self._space_id, self._scope, directory, name)
            self._cache.invalidate(self._space_id, self._scope, directory, None)

    def list_paths(self, path: str) -> list[str]:
        path = _checked(path)
        if self._inside_lock():
            return self._inner.list_paths(path)
        key = self._key(path, _LISTING, "")
        hit = self._cache.get(key)
        if hit is not _MISS:
            return list(hit)  # type: ignore[call-overload]
        with self._cache.filling(self._space_id):
            fill = self._cache.begin_fill(self._space_id)
            names = self._inner.list_paths(path)
            self._cache.put(key, tuple(names), fill)
            return names

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        # Only a listing already cached is sliced; a page never fills the cache, so a large
        # directory keeps the store's own paging.
        path = _checked(path)
        names = None
        if not self._inside_lock():
            hit = self._cache.get(self._key(path, _LISTING, ""))
            names = None if hit is _MISS else hit
        if names is None:
            return self._inner.list_page(path, after=after, limit=limit)
        start = 0 if after is None else bisect.bisect_right(names, after)  # type: ignore[arg-type]
        return list(names[start : start + limit]), start + limit < len(names)  # type: ignore[index]

    def mkdirs(self, path: str) -> None:
        path = _checked(path)
        try:
            self._inner.mkdirs(path)
        finally:
            for directory in _ancestors(path):
                self._cache.invalidate(self._space_id, self._scope, directory, None)
