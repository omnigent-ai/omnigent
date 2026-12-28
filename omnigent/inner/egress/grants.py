"""Inert, host-side network grant state for one sandbox lifetime."""

from __future__ import annotations

import ipaddress
import math
import time
from collections.abc import Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from threading import Lock

from .rules import is_dns_safe_host

_MAX_DESTINATIONS = 256


def _destination(host: str, port: int) -> tuple[str, int]:
    if not isinstance(host, str) or not 1 <= len(host) <= 253 or "%" in host:
        raise ValueError("host must be an exact ASCII DNS name or unscoped IP literal")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    try:
        normalized = str(ipaddress.ip_address(host))
    except ValueError:
        labels = host.split(".")
        if (
            not is_dns_safe_host(host)
            or len(labels) < 2
            or not labels[-1]
            or not labels[-1][0].isalpha()
            or any(
                not 1 <= len(label) <= 63 or not label[0].isalnum() or not label[-1].isalnum()
                for label in labels
            )
        ):
            raise ValueError("host must be an exact ASCII DNS name or IP literal") from None
        normalized = host.lower()
    return normalized, port


def _seconds(value: float, label: str) -> float:
    try:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError
        return float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"{label} must be finite seconds") from None


@dataclass(frozen=True)
class GrantSnapshot:
    """Immutable observation; use the bound ``allows`` method for live decisions."""

    generation: object
    version: int
    expires_at: float | None
    closed: bool

    @property
    def allowed_at_inspection(self) -> bool:
        """Report the decision at inspection time; this does not refresh expiry."""
        return not self.closed and self.expires_at is not None


@dataclass
class _GrantState:
    version: int = 0
    expires_at: float | None = None


class SandboxNetworkGrants:
    """Thread-safe default-deny grants for a trusted, finite destination set.

    DNS names require at least two labels and a letter at the start of the final
    label, excluding resolver search names and legacy numeric IP spellings. DNS
    case and IP spellings are normalized; there is no DNS lookup or address policy.
    IPv4-mapped IPv6 literals retain distinct keys from their IPv4 counterparts.
    The trusted constructor must choose destinations appropriate for its policy.

    Updates compare the destination's version and this instance's opaque generation
    by identity. Successful updates and observed expiry advance the version. A
    rejected update returns False; inspect again before making a *new* decision.
    Retrying a command must preserve its generation, version and absolute deadline.
    These values order local decisions; they are not authentication credentials.

    Expiry is checked lazily under the same lock as reads and updates, without
    timers. The trusted injected clock must be fast, nonblocking and must never
    re-enter this instance: it is called while the lock is held. Clock failure or
    regression permanently closes the instance. No state is shared, persisted,
    activated or recovered across sandbox lifetimes.
    """

    def __init__(
        self,
        trusted_destinations: Collection[tuple[str, int]],
        *,
        max_duration: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            not isinstance(trusted_destinations, Collection)
            or len(trusted_destinations) > _MAX_DESTINATIONS
        ):
            raise ValueError("trusted destinations must be a collection of at most 256 entries")
        self._max_duration = _seconds(max_duration, "max_duration")
        if self._max_duration <= 0:
            raise ValueError("max_duration must be positive")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._states: dict[tuple[str, int], _GrantState] = {}
        for destination in trusted_destinations:
            if not isinstance(destination, tuple) or len(destination) != 2:
                raise ValueError("trusted destinations must contain (host, port) tuples")
            self._states[_destination(*destination)] = _GrantState()
        self._generation = object()
        self._clock = clock
        self._last_now: float | None = None
        self._closed = False
        self._lock = Lock()

    def allows(self, host: str, port: int) -> bool:
        """Check one exact destination, denying malformed or untrusted inputs."""
        try:
            destination = _destination(host, port)
        except ValueError:
            return False
        with self._lock:
            if destination not in self._states:
                return False
            now = self._now()
            state = self._expire(destination, now)
            return now is not None and state.expires_at is not None

    def inspect(self, host: str, port: int) -> GrantSnapshot:
        """Observe a trusted destination, including its token for the next update."""
        destination = _destination(host, port)
        with self._lock:
            self._require_trusted(destination)
            state = self._expire(destination, self._now())
            return GrantSnapshot(
                self._generation,
                state.version,
                None if self._closed else state.expires_at,
                self._closed,
            )

    def grant(
        self,
        host: str,
        port: int,
        *,
        generation: object,
        expected_version: int,
        expires_at: float,
    ) -> bool:
        """Grant until an absolute deadline on the injected monotonic clock.

        Compute the deadline once when deciding the command. A deadline already
        reached is denied; a future deadline exceeding max_duration is invalid.
        A fresh version may explicitly renew an active grant or grant after expiry.
        max_duration bounds each lease; total renewal limits belong to the decision
        layer.
        """
        return self._update(
            host,
            port,
            generation=generation,
            expected_version=expected_version,
            expires_at=_seconds(expires_at, "expires_at"),
        )

    def revoke(
        self,
        host: str,
        port: int,
        *,
        generation: object,
        expected_version: int,
    ) -> bool:
        """Revoke at the observed version, invalidating pending older commands.

        False means the command was not applied. If a concurrent update won,
        inspect its version and make a fresh revocation decision before retrying.
        """
        return self._update(
            host, port, generation=generation, expected_version=expected_version, expires_at=None
        )

    def close(self) -> None:
        """Permanently deny every destination; repeated closes are harmless."""
        with self._lock:
            self._closed = True

    def _update(
        self,
        host: str,
        port: int,
        *,
        generation: object,
        expected_version: int,
        expires_at: float | None,
    ) -> bool:
        destination = _destination(host, port)
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("expected_version must be a nonnegative integer")
        with self._lock:
            self._require_trusted(destination)
            now = self._now()
            state = self._expire(destination, now)
            if (
                now is None
                or generation is not self._generation
                or expected_version != state.version
            ):
                return False
            if expires_at is not None:
                if expires_at <= now:
                    return False
                if expires_at - now > self._max_duration:
                    raise ValueError("expires_at exceeds max_duration")
            state.version += 1
            state.expires_at = expires_at
            return True

    def _require_trusted(self, destination: tuple[str, int]) -> None:
        if destination not in self._states:
            raise ValueError("destination is outside the trusted set")

    def _now(self) -> float | None:
        if self._closed:
            return None
        now = None
        with suppress(Exception):
            now = _seconds(self._clock(), "clock")
        if now is None or (self._last_now is not None and now < self._last_now):
            self._closed = True
            return None
        self._last_now = now
        return now

    def _expire(self, destination: tuple[str, int], now: float | None) -> _GrantState:
        state = self._states[destination]
        if now is not None and state.expires_at is not None and now >= state.expires_at:
            state.version += 1
            state.expires_at = None
        return state
