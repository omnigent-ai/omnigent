"""The owner's in-memory cache of space files.

A process that owns a space (see :mod:`omnigent.spaces.ownership`) serves its reads from
memory and commits its writes through this cache. The cache wraps a :class:`SpaceFiles`
and keeps, per directory, the files and listings read from it.

Each directory is a group with a fingerprint from :meth:`SpaceFiles.fingerprint`. A group
is trusted for ``revalidate_seconds``; after that its fingerprint is read again, and a
different fingerprint drops the group, so the next read goes to the store. A store that
returns no fingerprint is never cached. Writes made through the cache drop the affected
group and cache the written file under the group's new fingerprint.

Read-only access checks stay with the caller: the cache holds only what the caller's
checked reads returned.
"""

from __future__ import annotations

import bisect
import copy
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

from omnigent.stores.space_store import CapacityExceeded, SpaceFiles, StoreError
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
        return len(json.dumps(value, separators=(",", ":"), sort_keys=True)) + 64
    if isinstance(value, tuple):
        return sum(len(name) + 32 for name in value) + 64
    return 64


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
        self._entries: dict[EntryKey, tuple[int, object]] = {}  # insertion order is LRU order
        self._groups: dict[GroupKey, _Group] = {}
        self._bytes = 0
        self._space_bytes: dict[str, int] = {}

    def files(self, inner: SpaceFiles, space_id: str, scope: str) -> CachedSpaceFiles:
        """*inner*, cached under the space and scope (``"shared"``, or a viewer's key)."""
        return CachedSpaceFiles(inner, self, space_id, scope)

    # -- entries ------------------------------------------------------------------------

    def get(self, key: EntryKey) -> object:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return _MISS
            self._entries[key] = self._entries.pop(key)  # most recently used last
            return item[1]

    def put(self, group_key: GroupKey, key: EntryKey, value: object, fingerprint: object) -> None:
        """Cache *value* in its group. Skipped when the group's fingerprint has moved on."""
        size = _size_of(value)
        with self._lock:
            group = self._groups.get(group_key)
            if group is not None and group.fingerprint != fingerprint:
                return
            if size > self._per_space_bytes or size > self._max_bytes:
                return
            if key in self._entries:
                self._evict(key)
            space = key[0]
            while self._space_bytes.get(space, 0) + size > self._per_space_bytes:
                victim = self._oldest(lambda candidate: candidate[0] == space)
                if victim is None:
                    break
                self._evict(victim)
            while self._bytes + size > self._max_bytes and self._entries:
                self._evict(next(iter(self._entries)))
            group = self._groups.get(group_key)
            if group is None:
                group = _Group(fingerprint, self._clock())
                self._groups[group_key] = group
            self._entries[key] = (size, value)
            self._bytes += size
            self._space_bytes[space] = self._space_bytes.get(space, 0) + size
            group.children.add(key)

    def _oldest(self, matches: Callable[[EntryKey], bool]) -> EntryKey | None:
        for key in self._entries:
            if matches(key):
                return key
        return None

    def _evict(self, key: EntryKey) -> None:
        size, _ = self._entries.pop(key)
        self._bytes -= size
        space = key[0]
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
                del self._groups[group_key]

    # -- groups -------------------------------------------------------------------------

    def fresh_fingerprint(self, group_key: GroupKey) -> object | None:
        """The group's fingerprint while it is trusted, else ``None``."""
        with self._lock:
            group = self._groups.get(group_key)
            if group is None or self._clock() - group.checked_at >= self._revalidate:
                return None
            return group.fingerprint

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
            group = self._groups.get(group_key)
            if group is None:
                return
            for key in list(group.children):
                self._evict(key)
            self._groups.pop(group_key, None)

    def drop_subtree(self, space_id: str, scope: str, path: str) -> None:
        """Drop *path*'s groups and everything under it, and its parent's listing."""
        prefix = f"{path}/" if path else ""
        with self._lock:
            for group_key in list(self._groups):
                if group_key[:2] != (space_id, scope):
                    continue
                directory = group_key[2]
                if directory == path or directory.startswith(prefix):
                    self.drop_group(group_key)
            if path:
                self.drop_group((space_id, scope, _parent(path)))

    def drop_space(self, space_id: str) -> None:
        """Forget everything cached for a space, in every scope."""
        with self._lock:
            for group_key in list(self._groups):
                if group_key[0] == space_id:
                    self.drop_group(group_key)
            self._space_bytes.pop(space_id, None)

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

    def exclusive(self, name: str) -> Any:
        return self._inner.exclusive(name)

    def delete_tree(self, path: str) -> None:
        path = _normalized(path)
        self._inner.delete_tree(path)
        self._cache.drop_subtree(self._space_id, self._scope, path)

    def read_json(self, path: str) -> dict:
        path = _normalized(path)
        directory, name = _split(path)
        group_key = self._group(directory)
        key = (*group_key, _FILE, name)
        fingerprint = self._cache.fresh_fingerprint(group_key)
        if fingerprint is not None:
            hit = self._cache.get(key)
            if hit is not _MISS:
                return _private(hit)
        else:
            fingerprint = self._trusted_fingerprint(group_key, directory)
        value = self._inner.read_json(path)
        if fingerprint is not None:
            self._cache.put(group_key, key, _private(value), fingerprint)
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
            self._cache.put(group_key, (*group_key, _FILE, name), _private(value), fingerprint)

    def list_paths(self, path: str) -> list[str]:
        path = _normalized(path)
        group_key = self._group(path)
        key = (*group_key, _LISTING, "")
        fingerprint = self._trusted_fingerprint(group_key, path)
        if fingerprint is not None:
            hit = self._cache.get(key)
            if hit is not _MISS:
                return list(hit)  # type: ignore[call-overload]
        names = self._inner.list_paths(path)
        if fingerprint is not None:
            self._cache.put(group_key, key, tuple(names), fingerprint)
        return names

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        try:
            names = self.list_paths(path)
        except CapacityExceeded:
            return self._inner.list_page(_normalized(path), after=after, limit=limit)
        start = 0 if after is None else bisect.bisect_right(names, after)
        return names[start : start + limit], start + limit < len(names)

    def mkdirs(self, path: str) -> None:
        path = _normalized(path)
        self._inner.mkdirs(path)
        for directory in _ancestors(path):
            self._cache.drop_group(self._group(directory))

    def fingerprint(self, path: str) -> object | None:
        return self._inner.fingerprint(_normalized(path))
