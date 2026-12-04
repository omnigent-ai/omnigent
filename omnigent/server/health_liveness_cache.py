"""Short-lived database reads behind the ``/health`` poll's session liveness check.

Every open tab polls ``/health?session_ids=…`` every second or two, and each poll read
the sessions' runner and host bindings and the hosts' freshness from the database. This
keeps those reads per session id and per host id for a couple of seconds, so tabs asking
about the same or overlapping sessions share them, and a request reads only the ids it is
missing. Whether a runner tunnel is registered on this server is not kept: the caller
checks it live, so a tunnel dropping here still shows on the next poll. What another
replica holds, a host going stale, or a session being bound to a new runner shows within
the TTL. A failed read keeps nothing.

Only the polled ``/health`` route should use it. The session list and the live-update
pushes read the same check without re-polling, so a stale answer could stick there.

It also keeps, per viewer, which root sessions that viewer may read, for as long as the
permission store keeps a granted access decision (``OMNIGENT_ACL_RESOLVE_CACHE_TTL_S``).
Only granted answers are kept, each with the permission store's access generation, so a
grant or share change on this server drops them at once and a new grant shows at once.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Iterable

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.stores.conversation_store import SessionConnectivity
from omnigent.stores.permission_store.sqlalchemy_store import resolve_access_cache_ttl_s

_logger = logging.getLogger(__name__)

HEALTH_LIVENESS_TTL_ENV = "OMNIGENT_HEALTH_LIVENESS_TTL_S"
DEFAULT_HEALTH_LIVENESS_TTL_S = 2.0
# Enough for every session a busy server's tabs show; LRU beyond that.
MAX_KEPT_SESSIONS = 20_000
MAX_KEPT_HOSTS = 5_000
MAX_KEPT_ACCESS = 20_000


def health_liveness_ttl_s() -> float:
    """Seconds a liveness read is kept, from the environment; ``0`` turns keeping off."""
    raw = os.environ.get(HEALTH_LIVENESS_TTL_ENV, "").strip()
    if not raw:
        return DEFAULT_HEALTH_LIVENESS_TTL_S
    try:
        value = float(raw)
    except ValueError:
        _logger.warning("Ignoring %s=%r: not a number", HEALTH_LIVENESS_TTL_ENV, raw)
        return DEFAULT_HEALTH_LIVENESS_TTL_S
    if value < 0:
        _logger.warning("Ignoring %s=%r: negative", HEALTH_LIVENESS_TTL_ENV, raw)
        return DEFAULT_HEALTH_LIVENESS_TTL_S
    return value


class HealthLivenessReads:
    """Per-id connectivity rows and host online answers, each kept for ``ttl_s`` seconds."""

    def __init__(
        self,
        ttl_s: float | None = None,
        *,
        access_ttl_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        :param ttl_s: Seconds to keep a read, e.g. ``2.0``; ``0`` reads through every
            time. Defaults to :func:`health_liveness_ttl_s`.
        :param access_ttl_s: Seconds to keep a granted access answer, e.g. ``5.0``; ``0``
            checks every time. Defaults to the permission store's access cache TTL.
        :param clock: Monotonic clock, replaceable in tests.
        """
        self._ttl_s = health_liveness_ttl_s() if ttl_s is None else ttl_s
        self._access_ttl_s = resolve_access_cache_ttl_s() if access_ttl_s is None else access_ttl_s
        self._clock = clock
        # Each value is (expires_at, read); a session without a row is kept as None.
        self._sessions: WorkspaceScopedCache[str, tuple[float, SessionConnectivity | None]] = (
            WorkspaceScopedCache(lambda: LRUCache(maxsize=MAX_KEPT_SESSIONS), reset_on_error=True)
        )
        self._hosts: WorkspaceScopedCache[str, tuple[float, bool]] = WorkspaceScopedCache(
            lambda: LRUCache(maxsize=MAX_KEPT_HOSTS), reset_on_error=True
        )
        # (viewer, root session) -> (expires_at, access generation) for granted reads only.
        self._readable: WorkspaceScopedCache[tuple[str, str], tuple[float, int]] = (
            WorkspaceScopedCache(lambda: LRUCache(maxsize=MAX_KEPT_ACCESS), reset_on_error=True)
        )

    def connectivity(
        self,
        ids: Iterable[str],
        read: Callable[[list[str]], dict[str, SessionConnectivity]],
    ) -> dict[str, SessionConnectivity]:
        """The connectivity rows for *ids*, reading only those not kept or expired.

        :param ids: Session ids, e.g. ``["conv_abc", "conv_def"]``.
        :param read: The store's batch read; ids without a row are omitted from it.
        :returns: ``session_id -> SessionConnectivity`` for ids that have a row.
        """
        wanted = list(dict.fromkeys(ids))
        if not self._ttl_s:
            return read(wanted)
        started = self._clock()
        found: dict[str, SessionConnectivity] = {}
        missing: list[str] = []
        for session_id in wanted:
            kept = self._sessions.get(session_id)
            if kept is not None and kept[0] > started:
                if kept[1] is not None:
                    found[session_id] = kept[1]
            else:
                missing.append(session_id)
        if missing:
            fresh = read(missing)
            # Counted from before the read, so no answer is older than the TTL.
            expires_at = started + self._ttl_s
            for session_id in missing:
                row = fresh.get(session_id)
                self._sessions[session_id] = (expires_at, row)
                if row is not None:
                    found[session_id] = row
        return found

    def hosts_online(
        self, host_ids: Iterable[str], read: Callable[[list[str]], set[str]]
    ) -> set[str]:
        """The subset of *host_ids* online, reading only those not kept or expired.

        :param host_ids: Host ids, e.g. ``["host_abc"]``.
        :param read: The batch read returning the ids that are online and fresh.
        :returns: The ids whose host is online.
        """
        wanted = list(dict.fromkeys(host_ids))
        if not self._ttl_s:
            return read(wanted)
        started = self._clock()
        online: set[str] = set()
        missing: list[str] = []
        for host_id in wanted:
            kept = self._hosts.get(host_id)
            if kept is not None and kept[0] > started:
                if kept[1]:
                    online.add(host_id)
            else:
                missing.append(host_id)
        if missing:
            fresh = read(missing)
            expires_at = started + self._ttl_s
            for host_id in missing:
                self._hosts[host_id] = (expires_at, host_id in fresh)
            online |= fresh & set(missing)
        return online

    def readable_roots(
        self,
        viewer: str,
        roots: Iterable[str],
        generation: int,
        read: Callable[[list[str]], set[str]],
    ) -> set[str]:
        """The subset of *roots* *viewer* may read, reading only those not kept as readable.

        :param viewer: The signed-in caller, e.g. ``"alice@example.com"``.
        :param roots: Root session ids, e.g. ``["conv_abc"]``.
        :param generation: The permission store's access generation, sampled before the
            read, so a change during the read leaves nothing kept.
        :param read: The batch access check returning the readable ids.
        :returns: The roots *viewer* may read.
        """
        wanted = list(dict.fromkeys(roots))
        if not self._access_ttl_s:
            return read(wanted)
        started = self._clock()
        readable: set[str] = set()
        missing: list[str] = []
        for root in wanted:
            kept = self._readable.get((viewer, root))
            if kept is not None and kept[0] > started and kept[1] == generation:
                readable.add(root)
            else:
                missing.append(root)
        if missing:
            fresh = read(missing) & set(missing)
            expires_at = started + self._access_ttl_s
            for root in fresh:
                self._readable[(viewer, root)] = (expires_at, generation)
            readable |= fresh
        return readable
