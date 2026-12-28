"""Trusted, in-process grant ownership and retirement for one HTTP proxy."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from .grants import SandboxNetworkGrants, _destination

_MAX_ACTIVE_REQUESTS = 1024


class GrantAccessDenied(PermissionError):
    """Optional access ended or cannot be admitted."""


@dataclass(eq=False)
class GrantAdmission:
    """One resource's uninterrupted optional access, independent of renewals."""

    owner: ProxyGrantLifecycle
    destination: tuple[str, int]
    access_epoch: int
    retire: Callable[[], None]

    def require_active(self) -> None:
        """Reject a delayed open even if a newer approval followed revocation."""
        snapshot = self.owner.grants.inspect(*self.destination)
        if (
            self not in self.owner._admissions
            or not snapshot.allowed_at_inspection
            or snapshot.access_epoch != self.access_epoch
        ):
            raise GrantAccessDenied("optional network access has ended")

    def close(self) -> None:
        """Release completed work without retiring the underlying connection."""
        self.owner._admissions.discard(self)
        if not self.owner._admissions and self.owner._timer is not None:
            self.owner._timer.cancel()
            self.owner._timer = None


class ProxyGrantLifecycle:
    """Own one state, one coalesced update callback and one expiry timer.

    Timers exist only while optional requests or pooled transports remain owned.
    Admission and retirement run on the proxy loop; trusted updates cross threads.
    """

    def __init__(self, grants: SandboxNetworkGrants) -> None:
        self.grants = grants
        self._admissions: set[GrantAdmission] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._notification: asyncio.Handle | None = None
        self._notification_lock = Lock()
        self._closed = False
        grants._claim(self._notify)

    def start(self) -> None:
        """Attach this lifetime to its serving loop without starting background work."""
        loop = asyncio.get_running_loop()
        if self._closed or (self._loop is not None and self._loop is not loop):
            raise RuntimeError("grant lifecycle cannot be restarted on another loop")
        self._loop = loop

    def admit(self, host: str, port: int, retire: Callable[[], None]) -> GrantAdmission:
        """Register before any asynchronous optional work, or fail closed."""
        if self._closed or self._loop is None or len(self._admissions) >= _MAX_ACTIVE_REQUESTS:
            raise GrantAccessDenied("optional network admission unavailable")
        try:
            destination = _destination(host, port)
            snapshot = self.grants.inspect(*destination)
        except ValueError:
            raise GrantAccessDenied("destination has no optional approval") from None
        if not snapshot.allowed_at_inspection:
            raise GrantAccessDenied("destination has no optional approval")
        admission = GrantAdmission(self, destination, snapshot.access_epoch, retire)
        self._admissions.add(admission)
        self._refresh()
        admission.require_active()
        return admission

    def stop(self) -> None:
        """Permanently close the owned state and release every lifecycle resource."""
        with self._notification_lock:
            self._closed = True
            if self._notification is not None:
                self._notification.cancel()
                self._notification = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self.grants.close()
        admissions, self._admissions = self._admissions, set()
        for admission in admissions:
            admission.retire()

    def _notify(self) -> None:
        with self._notification_lock:
            if self._closed or self._loop is None or self._notification is not None:
                return
            self._notification = self._loop.call_soon_threadsafe(self._refresh)

    def _refresh(self) -> None:
        with self._notification_lock:
            if self._notification is not None:
                self._notification.cancel()
                self._notification = None
            if self._closed:
                return
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._admissions:
            return
        now, snapshots = self.grants._observe()
        deadlines: list[float] = []
        for admission in tuple(self._admissions):
            snapshot = snapshots[admission.destination]
            if (
                not snapshot.allowed_at_inspection
                or snapshot.access_epoch != admission.access_epoch
            ):
                self._admissions.discard(admission)
                admission.retire()
            elif snapshot.expires_at is not None:
                deadlines.append(snapshot.expires_at)
        if deadlines and now is not None:
            assert self._loop is not None
            self._timer = self._loop.call_later(min(deadlines) - now, self._refresh)
