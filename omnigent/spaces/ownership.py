"""Which server process owns a space, and the routing key clients send for it.

A deployment that runs several server processes can route every request for one space to
one of them (the owner), so the owner can keep the space's data in memory (see
:mod:`omnigent.stores.space_store.cache`). The server asks a :class:`SpaceOwnership` whether
it owns a space; a process that does not own it refuses the space's requests with
``wrong_replica`` and the routing key, and the client retries with that key.

OSS runs one process, so the default :class:`SingleProcessOwnership` owns every space. A
deployment that routes spaces replaces it through ``create_app(space_ownership=...)``, and may
override :meth:`SpaceOwnership.routing_key` to match its own router.

Before enabling ``space_owner_cache``:

Caching needs the feature flag on *and* an ownership provider that attests to the write fence
(:meth:`SpaceOwnership.writers_fenced` is True). Without attestation a process serves every
request uncached, writes included, so turning the flag on alone never makes stale reads
possible. The OSS default attests only when the operator sets ``owner_cache_single_process``
(``create_app(owner_cache_single_process=True)``), which asserts one server process with
exclusive access to the space storage.

1. Serve each space from one process at a time: the default :class:`SingleProcessOwnership`
   under that attestation, or a provider that guarantees exclusive ownership and reports a
   cache epoch. Do not enable it when several processes share one local store.
2. A multi-process provider attests only while every process that could write Spaces data runs
   the write fence. It withdraws the attestation before any writer without the fence can run,
   including during a rollback, and reports a new, higher cache epoch before it attests again:
   a process that saw no request while attestation was withdrawn cannot tell it was, and the
   new epoch drops what it cached. A withdrawal stops cached serving in each process at its
   next request; cached serving resumes only after the warm-up that follows re-attestation.
3. To roll back, turn the flag off and wait for the drain to end (the epoch reaches 0). During the
   drain, new requests are served uncached, while ownership refusals and write fencing stay on;
   the cache is dropped only when the drain ends. A process with the flag off writes without the
   fence, so the provider's attestation (item 2) must already be withdrawn before it runs.
4. A flag change must reach every process within the warm-up and the drain, 5 minutes each by
   default.
5. Clients that send the routing key ship first; that is the API break.
6. Bounded staleness: a cached entry is served for at most the cache's max age (60 seconds by
   default) after it was filled, then refilled from the store. Together with the time-bounded
   write fence and the grace period, this bounds how stale the owner can be after a write it
   missed (from another process, or a former owner's write that paused past the grace) to at
   most the max age.
7. One writer runs outside the fence: account cleanup (:mod:`omnigent.spaces.accounts`) deletes
   a deleted account's spaces directly and tells no cache. It runs only after the account's
   deletion has committed, which detaches its spaces, and removes each space's grants before
   deleting it. Permission checks are never cached, so no reader is let through to what an
   owner still holds of such a space, which is left to eviction.
"""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable

_logger = logging.getLogger(__name__)

__all__ = [
    "ROUTING_KEY_LENGTH",
    "SingleProcessOwnership",
    "SpaceOwnership",
    "routing_key",
]

ROUTING_KEY_LENGTH = 32


def routing_key(workspace_id: int | str | None, space_id: str) -> str:
    """The key that routes a space's requests: 32 lowercase hex characters.

    It hashes the workspace and the space, so the same space ID in two workspaces routes
    apart. Clients send it back as the ``X-Databricks-Omnigent-Slice-Key`` header.
    """
    digest = hashlib.sha256(f"{workspace_id or ''}:{space_id}".encode()).hexdigest()
    return digest[:ROUTING_KEY_LENGTH]


class SpaceOwnership(ABC):
    """Answers whether this server process owns a space.

    A provider calls :meth:`notify_acquired` when this process takes a space and
    :meth:`notify_lost` when it gives one up. Listeners (the owner cache, the push hub) then
    act on the change. A provider must report every acquisition, including one after an unknown
    interval, because the owner serves a newly acquired space uncached for a grace period.

    Threading: listeners run synchronously on the thread that calls ``notify_*``, and the owner
    cache's invalidation waits on a blocking lock. So notify from a worker thread, never from
    the event loop. The owner keeps its acquisition state on the event loop: it applies a
    notification once the loop next runs, and each request decides with every notification that
    arrived before it. :meth:`owns`, :meth:`routing_key`, :meth:`cache_epoch` and
    :meth:`writers_fenced` are called on the event loop and must not block (no I/O); they must
    also be safe to call from any thread.

    Lifetime: the app subscribes its listeners once, when it is built, and keeps them, so a
    provider serves one app for as long as that app runs. A provider kept for a later app would
    keep the earlier app's router and cache alive through those listeners.
    """

    def _listeners(self, name: str) -> list[Callable[[str], None]]:
        # Lazy, so a subclass that does not call super().__init__() still works.
        listeners: list[Callable[[str], None]] | None = self.__dict__.get(name)
        if listeners is None:
            listeners = self.__dict__[name] = []
        return listeners

    def _subscribe(self, name: str, listener: Callable[[str], None]) -> Callable[[], None]:
        listeners = self._listeners(name)
        listeners.append(listener)

        def unsubscribe() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return unsubscribe

    def _notify(self, name: str, space_id: str) -> None:
        for listener in list(self._listeners(name)):
            try:
                listener(space_id)
            except Exception:
                _logger.exception("space ownership listener failed")

    def writers_publish(self) -> bool:
        """Whether every writer for each space publishes to its owner's local stream.

        Opt in only after legacy writers have drained. Before rollback, withdraw this
        guarantee and wait for live streams to close before admitting legacy writes.
        A write fence alone does not establish publication coverage.
        """
        return False

    def writers_fenced(self) -> bool:
        """Whether every process that could write Spaces data runs the write fence, so this
        process may serve cached reads. ``False`` by default: a provider must attest, under the
        contract in item 2 of "Before enabling" in this module's docstring (including a new,
        higher :meth:`cache_epoch` before attesting again). Cached serving also needs a store
        that checks the fence (:attr:`~omnigent.stores.space_store.SpaceStore.runs_write_fence`).
        Called on every owner-cache decision, so it must not block and must be safe from any
        thread.

        A request that makes a space (a create, a copy, a template use) is fenced only by its
        deadline, or by the source space's ownership, and drops only its own process's cache of
        the new space when it ends. A provider that spreads spaces over several processes must
        send those requests to the new space's owner, or accept that the owner may serve what it
        read while the space was being made for up to the cache's max age.
        """
        return False

    def cache_epoch(self) -> int | None:
        """The owner cache's epoch: 0 while the cache is off, a positive number while it is on.

        Every cache entry is tagged with the epoch it was filled under, and a process serves from
        its cache only under the epoch it currently observes. A change to a positive epoch is
        treated like turning the cache on: the cache is dropped and warms up again. So turning the
        cache back on must use a new, higher epoch than any used before, and an epoch value is
        never reused. ``None`` (the default) lets the feature flag decide: 1 while the
        ``space_owner_cache`` feature is on, 0 while it is off, for a
        :class:`SingleProcessOwnership` that attests. A provider that is not single-process and
        gives no epoch serves every read uncached. The flag may change while the process runs;
        each change follows the epoch rules.
        """
        return None

    def on_lost(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Call *listener* with a space ID when this process loses it; returns an unsubscribe."""
        return self._subscribe("_lost_listeners", listener)

    def notify_lost(self, space_id: str) -> None:
        """Tell the listeners that this process no longer owns *space_id*.

        Call it before :meth:`owns` stops answering ``True`` for the space, or at the same time;
        a write admitted under the earlier acquisition is refused once the call returns.
        """
        self._notify("_lost_listeners", space_id)

    def on_acquired(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Call *listener* with a space ID when this process takes it; returns an unsubscribe."""
        return self._subscribe("_acquired_listeners", listener)

    def notify_acquired(self, space_id: str) -> None:
        """Tell the listeners that this process has taken *space_id*.

        Call it, and let it return, before :meth:`owns` answers ``True`` for the new
        acquisition: its grace period starts at this call, and a request that sees the new
        ownership before it would be served as if the earlier acquisition still held.
        """
        self._notify("_acquired_listeners", space_id)

    @abstractmethod
    def owns(self, space_id: str) -> bool | None:
        """``True`` when this process owns the space, ``False`` when another does.

        ``None`` means the process cannot tell: reads are served without the owner's cache, and
        writes are refused with a retryable error.
        """

    def routing_key(self, workspace_id: int | str | None, space_id: str) -> str:
        """The key a client sends for the space; overridable to match the deployment's router."""
        return routing_key(workspace_id, space_id)


class SingleProcessOwnership(SpaceOwnership):
    """The OSS default: one process, which owns every space.

    It attests to the write fence only when *attested* is set, which asserts that one server
    process has exclusive access to the space storage. Off by default, so turning the owner
    cache on alone keeps reads uncached.
    """

    def __init__(self, *, attested: bool = False) -> None:
        self._attested = attested

    def owns(self, space_id: str) -> bool | None:  # noqa: ARG002
        return True

    def writers_publish(self) -> bool:
        return self._attested

    def writers_fenced(self) -> bool:
        return self._attested
