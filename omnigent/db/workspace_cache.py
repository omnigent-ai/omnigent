"""Workspace-namespaced in-process caches.

One OSS server process serves many workspaces: multi-tenant deployments
bind :func:`~omnigent.db.db_models.current_workspace_id` per request (OSS
leaves it at the default ``0``). A module-level cache keyed by a
workspace-collidable id therefore leaks across tenants on a shared pod —
``conversation_id`` / ``session_id`` collide across workspaces (imported
sessions), and one ``user_id`` / email can belong to several workspaces —
so a request in workspace B can read the value workspace A cached.

:class:`WorkspaceScopedCache` and :class:`WorkspaceScopedSet` wrap a
backing mapping / set and namespace every entry by the active workspace:
the caller passes the bare id, the wrapper stores it under
``(current_workspace_id(), key)``. Per-key operations and iteration see
only the current workspace's slice, so call sites stay unchanged while
cross-tenant reads become impossible. :meth:`WorkspaceScopedCache.clear`
is the one exception — a global reset primitive that wipes every
workspace, matching its only callers (process-wide store re-wiring and
"invalidate everything" seams).

Every operation on the backing mapping runs under a per-instance lock:
``cachetools`` caches are not thread-safe, and these globals are reached
both from the event loop and from ``asyncio.to_thread`` workers.

The ``dev/lint/lint_workspace_scoped_cache.py`` hook requires every
module-level cache-like global under ``omnigent/server`` and
``omnigent/runtime`` to be one of these types, unless it is allow-listed
there because its key is already globally unique (``call_id``,
``runner_id``, ``elicitation_id``, …) or already contains the workspace id.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from typing import Any, Generic, TypeVar, overload

from omnigent.db.db_models import current_workspace_id

K = TypeVar("K")
V = TypeVar("V")
D = TypeVar("D")

_logger = logging.getLogger(__name__)

# Sentinel distinguishing "no default supplied" from an explicit ``None``
# default in :meth:`WorkspaceScopedCache.pop`.
_MISSING: object = object()
# nullcontext has no entry/exit state, so non-recovering operations can share it.
_NO_ERROR_RECOVERY = nullcontext()


class WorkspaceScopedCache(Generic[K, V]):
    """A dict-like cache whose keys are transparently namespaced by workspace.

    Construct with a *factory* producing the backing
    ``MutableMapping[tuple[int, K], V]`` — ``dict`` (default) for an
    unbounded cache, or e.g. ``lambda: cachetools.LRUCache(maxsize=4096)``
    for a bounded one (eviction then bounds the combined cross-workspace
    keyspace, exactly as a raw tuple-keyed cache would).

    Every per-key operation and all iteration are scoped to
    ``current_workspace_id()``. Iteration returns list snapshots so callers
    can mutate during a sweep.
    """

    def __init__(
        self,
        factory: Callable[[], MutableMapping[tuple[int, K], V]] = dict,
        *,
        reset_on_error: bool = False,
    ) -> None:
        """
        :param factory: Produces the backing mapping.
        :param reset_on_error: For pure caches only. When ``True``, a
            failure raised by the backing mapping in :meth:`get`, ``in``,
            ``pop(key, default)``, :meth:`setdefault`, :meth:`update` or
            assignment is logged, the backing mapping is replaced with a
            fresh one, and the call degrades to a miss / no-op so callers
            fall back to their source of truth instead of failing until
            restart.
        """
        self._factory = factory
        self._backing: MutableMapping[tuple[int, K], V] = factory()
        self._lock = threading.Lock()
        self._reset_on_error = reset_on_error
        # Only the owned plain dict has no eviction or external mutations.
        # Keep the shared backing for cross-workspace insertion order.
        self._indexed_backing = self._backing if factory is dict else None
        self._workspace_entries: dict[int, dict[K, V]] = {}

    def _scoped(self, key: K) -> tuple[int, K]:
        return (current_workspace_id(), key)

    def _remember_entry(self, scoped: tuple[int, K], value: V) -> None:
        if self._backing is self._indexed_backing:
            try:
                self._workspace_entries.setdefault(scoped[0], {})[scoped[1]] = value
            except Exception:
                self._discard_workspace_index()
                with suppress(Exception):
                    _logger.warning(
                        "Discarding workspace iteration index after a write failed", exc_info=True
                    )

    def _forget_entry(self, scoped: tuple[int, K]) -> None:
        if self._backing is self._indexed_backing:
            try:
                entries = self._workspace_entries.get(scoped[0])
                if entries is not None:
                    entries.pop(scoped[1], None)
                    if not entries:
                        del self._workspace_entries[scoped[0]]
            except Exception:
                self._discard_workspace_index()
                with suppress(Exception):
                    _logger.warning(
                        "Discarding workspace iteration index after removal failed", exc_info=True
                    )

    def _discard_workspace_index(self) -> None:
        # The backing is authoritative even if optional bookkeeping fails after a write.
        self._indexed_backing = None
        self._workspace_entries.clear()

    def _reset_on_backing_error(self, operation: str) -> AbstractContextManager[None]:
        if not self._reset_on_error:
            return _NO_ERROR_RECOVERY
        return self._recover_backing_error(operation)

    @contextmanager
    def _recover_backing_error(self, operation: str) -> Iterator[None]:
        """Caller holds the lock so a failed operation and reset stay atomic."""
        try:
            yield
        except Exception as error:
            if not self._reset_on_error:
                raise
            _logger.warning(
                "Resetting workspace-scoped cache after %s failed on %s",
                operation,
                type(self._backing).__name__,
                exc_info=error,
            )
            self._backing = self._factory()
            self._indexed_backing = self._backing if self._factory is dict else None
            self._workspace_entries.clear()

    def __getitem__(self, key: K) -> V:
        with self._lock:
            return self._backing[self._scoped(key)]

    def __setitem__(self, key: K, value: V) -> None:
        scoped = self._scoped(key)
        with self._lock, self._reset_on_backing_error("set"):
            self._backing[scoped] = value
            self._remember_entry(scoped, value)

    def __delitem__(self, key: K) -> None:
        scoped = self._scoped(key)
        with self._lock:
            del self._backing[scoped]
            self._forget_entry(scoped)

    def __contains__(self, key: object) -> bool:
        scoped = (current_workspace_id(), key)
        with self._lock, self._reset_on_backing_error("contains"):
            return scoped in self._backing
        return False

    @overload
    def get(self, key: K) -> V | None:
        """Return the current workspace's value, or ``None`` if absent."""

    @overload
    def get(self, key: K, default: V) -> V:
        """Return the current workspace's value, or *default* if absent."""

    @overload
    def get(self, key: K, default: D) -> V | D:
        """Return the current workspace's value, or *default* if absent."""

    def get(self, key: K, default: Any = None) -> Any:
        scoped = self._scoped(key)
        with self._lock, self._reset_on_backing_error("get"):
            return self._backing.get(scoped, default)
        return default

    def setdefault(self, key: K, default: V) -> V:
        scoped = self._scoped(key)
        with self._lock, self._reset_on_backing_error("setdefault"):
            value = self._backing.setdefault(scoped, default)
            if value is default:
                self._remember_entry(scoped, value)
            return value
        return default

    def update(self, other: Mapping[K, V]) -> None:
        """Merge *other*'s entries into the current workspace's slice."""
        ws = current_workspace_id()
        # Source reads may reenter this cache; only backing writes need its lock.
        entries = list(other.items())
        with self._lock, self._reset_on_backing_error("update"):
            for key, value in entries:
                scoped = (ws, key)
                self._backing[scoped] = value
                self._remember_entry(scoped, value)

    @overload
    def pop(self, key: K) -> V:
        """Pop the current workspace's value; raise ``KeyError`` if absent."""

    @overload
    def pop(self, key: K, default: D) -> V | D:
        """Pop the current workspace's value, or return *default* if absent."""

    def pop(self, key: K, default: Any = _MISSING) -> Any:
        scoped = self._scoped(key)
        with self._lock:
            if default is _MISSING:
                value = self._backing.pop(scoped)
                self._forget_entry(scoped)
                return value
            with self._reset_on_backing_error("pop"):
                value = self._backing.pop(scoped, default)
                self._forget_entry(scoped)
                return value
        return default

    def keys(self) -> list[K]:
        """Current workspace's keys, in backing order (a snapshot)."""
        ws = current_workspace_id()
        with self._lock:
            if self._backing is self._indexed_backing:
                return list(self._workspace_entries.get(ws, ()))
            return [key for (w, key) in self._backing if w == ws]

    def values(self) -> list[V]:
        """Current workspace's values (a snapshot)."""
        ws = current_workspace_id()
        with self._lock:
            if self._backing is self._indexed_backing:
                entries = self._workspace_entries.get(ws)
                return list(entries.values()) if entries is not None else []
            return [value for (w, _key), value in self._backing.items() if w == ws]

    def items(self) -> list[tuple[K, V]]:
        """Current workspace's ``(key, value)`` pairs (a snapshot)."""
        ws = current_workspace_id()
        with self._lock:
            if self._backing is self._indexed_backing:
                entries = self._workspace_entries.get(ws)
                return list(entries.items()) if entries is not None else []
            return [(key, value) for (w, key), value in self._backing.items() if w == ws]

    def __iter__(self) -> Iterator[K]:
        return iter(self.keys())

    def __len__(self) -> int:
        """Number of entries in the current workspace only."""
        ws = current_workspace_id()
        with self._lock:
            if self._backing is self._indexed_backing:
                return len(self._workspace_entries.get(ws, ()))
            return sum(1 for (w, _key) in self._backing if w == ws)

    def clear(self) -> None:
        """Drop EVERY workspace's entries (process-wide reset primitive)."""
        with self._lock:
            self._backing.clear()
            self._workspace_entries.clear()

    def all_items(self) -> list[tuple[tuple[int, K], V]]:
        """Snapshot every workspace's entries for a context-free background sweep."""
        with self._lock:
            return list(self._backing.items())

    def all_values(self) -> list[V]:
        """Every workspace's values — the cross-workspace escape hatch.

        For the rare global sweep that must run context-free (e.g. the
        server-shutdown broadcast in :mod:`omnigent.runtime.session_stream`,
        which signals all subscribers regardless of workspace). Ordinary
        callers use :meth:`values`.
        """
        with self._lock:
            return list(self._backing.values())


class WorkspaceScopedSet(Generic[K]):
    """A set whose members are transparently namespaced by workspace.

    Membership, iteration, and length are scoped to
    ``current_workspace_id()``; :meth:`clear` wipes every workspace.
    """

    def __init__(self) -> None:
        self._backing: set[tuple[int, K]] = set()

    def add(self, key: K) -> None:
        self._backing.add((current_workspace_id(), key))

    def discard(self, key: K) -> None:
        self._backing.discard((current_workspace_id(), key))

    def __contains__(self, key: object) -> bool:
        return (current_workspace_id(), key) in self._backing

    def __iter__(self) -> Iterator[K]:
        ws = current_workspace_id()
        return iter([key for (w, key) in self._backing if w == ws])

    def __len__(self) -> int:
        ws = current_workspace_id()
        return sum(1 for (w, _key) in self._backing if w == ws)

    def clear(self) -> None:
        """Drop EVERY workspace's members (process-wide reset primitive)."""
        self._backing.clear()


__all__ = ["WorkspaceScopedCache", "WorkspaceScopedSet"]
