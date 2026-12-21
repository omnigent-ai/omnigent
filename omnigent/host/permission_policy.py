"""The permission modes a harness's admin policy forbids on this host, for the New Chat picker.

Only Genie has a reader: its ``requirements.toml``, read through ``genie app-server``
(:func:`~omnigent.inner.genie_executor.probe_genie_forbidden_permission_modes`). An answer,
including "couldn't read it", is reused for ``ttl_s`` so an open picker doesn't spawn Genie
on every request; concurrent requests share one probe.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from omnigent.inner.genie_executor import probe_genie_forbidden_permission_modes

_PROBE_TTL_S = 30.0

_Probe = Callable[[], Awaitable[dict[str, str] | None]]


class HostPermissionPolicies:
    """Cached per-harness answers to "which permission modes does the admin policy forbid?"."""

    def __init__(
        self,
        *,
        probe: _Probe | None = None,
        ttl_s: float = _PROBE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        :param probe: Reads Genie's forbidden modes; defaults to the Genie app-server probe.
        :param ttl_s: Seconds an answer is reused, e.g. ``30.0``.
        :param clock: Monotonic seconds, replaceable in tests.
        """
        self._probe = probe
        self._ttl_s = ttl_s
        self._clock = clock
        self._answer: tuple[float, dict[str, str] | None] | None = None
        self._pending: asyncio.Task[dict[str, str] | None] | None = None

    async def forbidden_modes(self, harness: str) -> dict[str, str] | None:
        """Mode id to reason for ``harness``, ``{}`` when nothing is forbidden, ``None`` if unread.

        :param harness: Harness id, e.g. ``"genie"``; any other has no policy reader.
        """
        if harness != "genie":
            return {}
        answer = self._answer
        if answer is not None and self._clock() - answer[0] < self._ttl_s:
            return dict(answer[1]) if answer[1] is not None else None
        if self._pending is None:
            self._pending = asyncio.ensure_future(self._probe_and_remember())
        # Shielded: a cancelled request leaves the probe for the next one.
        forbidden = await asyncio.shield(self._pending)
        return dict(forbidden) if forbidden is not None else None

    async def _probe_and_remember(self) -> dict[str, str] | None:
        probe = self._probe or probe_genie_forbidden_permission_modes
        try:
            forbidden = await probe()
        finally:
            self._pending = None
        self._answer = (self._clock(), forbidden)
        return forbidden
