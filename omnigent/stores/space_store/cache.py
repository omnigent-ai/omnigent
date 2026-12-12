"""The owner's in-memory cache of space files.

A process that owns a space (see :mod:`omnigent.spaces.ownership`) serves its reads from
memory and commits its writes through this cache. The cache wraps a :class:`SpaceFiles`
and keeps, per directory, the files and listings read from it.

Each directory is a group with a fingerprint from :meth:`SpaceFiles.fingerprint`. A group
is trusted for ``revalidate_seconds``; after that its fingerprint is read again, and a
different fingerprint drops the group, so the next read goes to the store. A store that
returns no fingerprint is never cached. Writes made through the cache drop the affected
group and cache the written file under the group's new fingerprint.

Every invalidation bumps the space's epoch. A read captures the epoch before it reaches the
store and fills the cache only if the epoch has not moved since, so a slow read can never
restore state that a concurrent write has already superseded.

Read-only access checks stay with the caller: the cache holds only what the caller's
checked reads returned.
"""

from __future__ import annotations

import bisect
import contextlib
import copy
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Final

from omnigent.stores.space_store import SpaceFiles, StoreError
from omnigent.stores.space_store.group_commit import GroupCommit

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_PER_SPACE_BYTES",
    "DEFAULT_REVALIDATE_SECONDS",
    "CachedSpaceFiles",
    "SpaceCache",
]

DEFAULT_MAX_BYTES: Final = 2 * 1024**3
DEFAULT_PER_SPACE_BYTES: Final = 256 * 1024**2
DEFAULT_REVALIDATE_SECONDS: Final = 60.0

_FILE: Final = "f"
_LISTING: Final = "l"
_MISS: Final = object()
# Attributes of the wrapped store that callers may probe with getattr. They are forwarded
# uncached: the cache serves only the read methods it wraps.
_FORWARDED_UNCACHED: Final = frozenset({"read_json_batch", "list_paths_batch", "batches_reads"})
# Retained Python objects are several times their JSON size; estimates stay conservative.
_RETAINED_FACTOR: Final = 3
_OVERHEAD_BYTES: Final = 128

# (space ID, scope, directory) for a group; a group key extended by ("f"|"l", name) for an entry.
GroupKey = tuple[str, str, str]
EntryKey = tuple[str, str, str, str, str]


@dataclass
class _Group:
    fingerprint: object
    checked_at: float
    children: set[EntryKey] = field(default_factory=set)


def _normalized(path: str) -> str:
    """Directory and file paths without empty components, so aliases share one group."""
    return "/".join(part for part in path.split("/") if part)


def _split(path: str) -> tuple[str, str]:
    directory, _, name = path.rpartition("/")
    return directory, name


def _parent(directory: str) -> str:
    return directory.rpartition("/")[0]


def _ancestors(path: str) -> list[str]:
    """The root and every directory above *path*: the ones a mkdir of *path* changes."""
    parts = path.split("/") if path else []
    return [""] + ["/".join(parts[:end]) for end in range(1, len(parts))]


def _size_of(value: object) -> int:
    if isinstance(value, dict):
        encoded = len(json.dumps(value, separators=(",", ":"), sort_keys=True))
        return encoded * _RETAINED_FACTOR + _OVERHEAD_BYTES
    if isinstance(value, tuple):
        return sum(len(name) * _RETAINED_FACTOR + 80 for name in value) + _OVERHEAD_BYTES
    return _OVERHEAD_BYTES


def _private(value: Any) -> Any:
    """A copy the cache owns, so callers cannot change what it holds."""
    return copy.deepcopy(value)


class SpaceCache:
    """Bounded, in-memory file cache shared by one process's spaces.

    :param max_bytes: Total bytes of cached entries.
    :param per_space_bytes: Bytes one space may hold; a space over it evicts its own oldest
        entries first, so one large space cannot push out every other.
    :param revalidate_seconds: How long a group is trusted before its fingerprint is read again.
    :param clock: Monotonic clock, injectable for tests.
    :param commit: Group commit for writes; a new one by default.
    """

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        per_space_bytes: int = DEFAULT_PER_SPACE_BYTES,
        revalidate_seconds: float = DEFAULT_REVALIDATE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        commit: GroupCommit | None = None,
    ) -> None:
        self._max_bytes = max_bytes
        self._per_space_bytes = per_space_bytes
        self._revalidate = revalidate_seconds
        self._clock = clock
        self.commit = commit if commit is not None else GroupCommit()
        self._lock = threading.RLock()
        # Insertion order is LRU order, globally and per space.
        self._entries: OrderedDict[EntryKey, tuple[int, object]] = OrderedDict()
        self._space_entries: dict[str, OrderedDict[EntryKey, int]] = {}
        self._groups: dict[GroupKey, _Group] = {}
        self._space_groups: dict[str, set[GroupKey]] = {}
        # One counter feeds every epoch, so a retired space never reuses an epoch a fill holds.
        self._epochs: dict[str, int] = {}
        self._epoch_counter = 0
        self._filling: dict[str, int] = {}
        self._bytes = 0
        self._space_bytes: dict[str, int] = {}

    def files(self, inner: SpaceFiles, space_id: str, scope: str) -> CachedSpaceFiles:
        """*inner*, cached under the space and scope (``"shared"``, or a viewer's key)."""
        return CachedSpaceFiles(inner, self, space_id, scope)

    def holds_or_filling(self, space_id: str) -> bool:
        """Whether state is cached for *space_id* or being filled. Lock-free membership."""
        return space_id in self._space_groups or space_id in self._filling

    def epoch(self, space_id: str) -> int:
        """The space's invalidation epoch. A fill is accepted only if it is unchanged."""
        with self._lock:
            return self._epochs.get(space_id, 0)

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
        self._epoch_counter += 1
        self._epochs[space_id] = self._epoch_counter

    def _retire_if_idle(self, space_id: str) -> None:
        """Forget a space's epoch once nothing can hold it: no fill in flight, nothing cached."""
        if space_id not in self._filling and space_id not in self._space_groups:
            self._epochs.pop(space_id, None)

    # -- entries ------------------------------------------------------------------------

    def get(self, key: EntryKey) -> object:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return _MISS
            self._entries.move_to_end(key)
            self._space_entries[key[0]].move_to_end(key)
            return item[1]

    def put(
        self,
        group_key: GroupKey,
        key: EntryKey,
        value: object,
        fingerprint: object,
        epoch: int,
    ) -> None:
        """Cache *value* in its group, unless the space was invalidated since *epoch*.

        Also skipped when the group's fingerprint has moved on.
        """
        space = key[0]
        size = _size_of(value)
        with self._lock:
            if self._epochs.get(space, 0) != epoch:
                return
            group = self._groups.get(group_key)
            if group is not None and group.fingerprint != fingerprint:
                return
            if size > self._per_space_bytes or size > self._max_bytes:
                return
            if key in self._entries:
                self._evict(key)
            space_order = self._space_entries.setdefault(space, OrderedDict())
            while self._space_bytes.get(space, 0) + size > self._per_space_bytes and space_order:
                self._evict(next(iter(space_order)))
            while self._bytes + size > self._max_bytes and self._entries:
                self._evict(next(iter(self._entries)))
            group = self._groups.get(group_key)
            if group is None:
                group = _Group(fingerprint, self._clock())
                self._groups[group_key] = group
                self._space_groups.setdefault(space, set()).add(group_key)
            self._entries[key] = (size, value)
            space_order[key] = size
            self._bytes += size
            self._space_bytes[space] = self._space_bytes.get(space, 0) + size
            group.children.add(key)

    def _evict(self, key: EntryKey) -> None:
        size, _ = self._entries.pop(key)
        self._bytes -= size
        space = key[0]
        self._space_entries[space].pop(key, None)
        remaining = self._space_bytes.get(space, 0) - size
        if remaining > 0:
            self._space_bytes[space] = remaining
        else:
            self._space_bytes.pop(space, None)
        group_key = key[:3]
        group = self._groups.get(group_key)
        if group is not None:
            group.children.discard(key)
            if not group.children:
                self._remove_group(group_key)

    def _remove_group(self, group_key: GroupKey) -> None:
        self._groups.pop(group_key, None)
        groups = self._space_groups.get(group_key[0])
        if groups is not None:
            groups.discard(group_key)
            if not groups:
                self._space_groups.pop(group_key[0], None)
                self._retire_if_idle(group_key[0])

    # -- groups -------------------------------------------------------------------------

    def fresh_fingerprint(self, group_key: GroupKey) -> object | None:
        """The group's fingerprint while it is trusted, else ``None``."""
        with self._lock:
            group = self._groups.get(group_key)
            if group is None or self._clock() - group.checked_at >= self._revalidate:
                return None
            return group.fingerprint

    def cached_names(self, group_key: GroupKey) -> tuple[str, ...] | None:
        """The directory's cached listing while it is trusted, else ``None``. Never fills."""
        with self._lock:
            if self.fresh_fingerprint(group_key) is None:
                return None
            hit = self.get((*group_key, _LISTING, ""))
            return None if hit is _MISS else hit  # type: ignore[return-value]

    def settle(self, group_key: GroupKey, fingerprint: object) -> None:
        """Trust the group again when *fingerprint* matches it; drop it when it differs."""
        with self._lock:
            group = self._groups.get(group_key)
            if group is None:
                return
            if group.fingerprint == fingerprint:
                group.checked_at = self._clock()
            else:
                self.drop_group(group_key)

    def drop_group(self, group_key: GroupKey) -> None:
        with self._lock:
            self._bump(group_key[0])
            self._drop_group_locked(group_key)

    def _drop_group_locked(self, group_key: GroupKey) -> None:
        group = self._groups.get(group_key)
        if group is None:
            return
        for key in list(group.children):
            self._evict(key)
        self._remove_group(group_key)

    def drop_subtree(self, space_id: str, scope: str, path: str) -> None:
        """Drop *path*'s groups and everything under it, and its parent's listing."""
        prefix = f"{path}/" if path else ""
        with self._lock:
            self._bump(space_id)
            for group_key in list(self._space_groups.get(space_id, ())):
                directory = group_key[2]
                if group_key[1] == scope and (directory == path or directory.startswith(prefix)):
                    self._drop_group_locked(group_key)
            if path:
                self._drop_group_locked((space_id, scope, _parent(path)))

    def drop_space(self, space_id: str) -> None:
        """Forget everything cached for a space, in every scope."""
        with self._lock:
            self._bump(space_id)
            for group_key in list(self._space_groups.get(space_id, ())):
                self._drop_group_locked(group_key)
            self._space_entries.pop(space_id, None)
            self._space_bytes.pop(space_id, None)
            self._retire_if_idle(space_id)

    def cached_bytes(self) -> int:
        with self._lock:
            return self._bytes


class CachedSpaceFiles(SpaceFiles):
    """A :class:`SpaceFiles` whose reads are served from a :class:`SpaceCache` when trusted."""

    def __init__(self, inner: SpaceFiles, cache: SpaceCache, space_id: str, scope: str) -> None:
        self._inner = inner
        self._cache = cache
        self._space_id = space_id
        self._scope = scope
        # Reads inside a store lock go to the store: a cached value may predate a write that
        # the lock holder must see (a tombstone reclaimed by another writer, for one).
        self._locked = threading.local()

    def _inside_lock(self) -> bool:
        return getattr(self._locked, "depth", 0) > 0

    @property
    def supports_delete(self) -> bool:  # type: ignore[override]
        return self._inner.supports_delete

    def __getattr__(self, name: str) -> Any:
        if name in _FORWARDED_UNCACHED:
            return getattr(self._inner, name)
        raise AttributeError(name)

    def _group(self, directory: str) -> GroupKey:
        return (self._space_id, self._scope, directory)

    def _trusted_fingerprint(self, group_key: GroupKey, directory: str) -> object | None:
        """A fingerprint that entries read now may be cached under, or ``None`` to bypass."""
        fresh = self._cache.fresh_fingerprint(group_key)
        if fresh is not None:
            return fresh
        current = self._inner.fingerprint(directory)
        if current is None:
            self._cache.drop_group(group_key)
            return None
        self._cache.settle(group_key, current)
        return current

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        with self._inner.exclusive(name) as held:
            depth = getattr(self._locked, "depth", 0)
            self._locked.depth = depth + 1
            try:
                yield held
            finally:
                self._locked.depth = depth

    def delete_tree(self, path: str) -> None:
        path = _normalized(path)
        self._inner.delete_tree(path)
        self._cache.drop_subtree(self._space_id, self._scope, path)

    def read_json(self, path: str) -> dict:
        path = _normalized(path)
        if self._inside_lock():
            return self._inner.read_json(path)
        directory, name = _split(path)
        group_key = self._group(directory)
        key = (*group_key, _FILE, name)
        with self._cache.filling(self._space_id):
            fingerprint = self._cache.fresh_fingerprint(group_key)
            if fingerprint is not None:
                hit = self._cache.get(key)
                if hit is not _MISS:
                    return _private(hit)
            else:
                fingerprint = self._trusted_fingerprint(group_key, directory)
            epoch = self._cache.epoch(self._space_id)
            value = self._inner.read_json(path)
            if fingerprint is not None:
                self._cache.put(group_key, key, _private(value), fingerprint, epoch)
            return value

    def create_json(self, path: str, value: dict) -> None:
        path = _normalized(path)
        directory, name = _split(path)
        self._cache.commit.run(lambda: self._inner.create_json(path, value))
        group_key = self._group(directory)
        self._cache.drop_group(group_key)
        try:
            fingerprint = self._inner.fingerprint(directory)
        except StoreError:
            return
        if fingerprint is not None:
            epoch = self._cache.epoch(self._space_id)
            key = (*group_key, _FILE, name)
            self._cache.put(group_key, key, _private(value), fingerprint, epoch)

    def list_paths(self, path: str) -> list[str]:
        path = _normalized(path)
        if self._inside_lock():
            return self._inner.list_paths(path)
        group_key = self._group(path)
        key = (*group_key, _LISTING, "")
        with self._cache.filling(self._space_id):
            fingerprint = self._trusted_fingerprint(group_key, path)
            if fingerprint is not None:
                hit = self._cache.get(key)
                if hit is not _MISS:
                    return list(hit)  # type: ignore[call-overload]
            epoch = self._cache.epoch(self._space_id)
            names = self._inner.list_paths(path)
            if fingerprint is not None:
                self._cache.put(group_key, key, tuple(names), fingerprint, epoch)
            return names

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        # Only a trusted listing already cached is sliced; a page never fills the cache, so a
        # large directory keeps the store's own paging.
        names = (
            None
            if self._inside_lock()
            else self._cache.cached_names(self._group(_normalized(path)))
        )
        if names is None:
            return self._inner.list_page(_normalized(path), after=after, limit=limit)
        start = 0 if after is None else bisect.bisect_right(names, after)
        return list(names[start : start + limit]), start + limit < len(names)

    def mkdirs(self, path: str) -> None:
        path = _normalized(path)
        self._inner.mkdirs(path)
        for directory in _ancestors(path):
            self._cache.drop_group(self._group(directory))

    def fingerprint(self, path: str) -> object | None:
        return self._inner.fingerprint(_normalized(path))
