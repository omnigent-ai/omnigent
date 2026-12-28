"""Inactive launch-owner adapter; no authentication, transport or project writes."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import RLock

from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlCapabilities,
    NetworkControlProvider,
    NetworkGrantChange,
    NetworkGrantObservation,
    change_confirmed,
)
from omnigent.planes.grant_decisions import HttpCapability, NamedTcpCapability
from omnigent.planes.grant_operations import (
    MAX_REQUEST_IDS,
    GrantDestination,
    GrantKey,
    NetworkIntent,
    TrustedHostBinding,
)

MAX_WITHDRAWAL_IDS = 32


class GrantBindingError(ValueError):
    """A local binding refusal, never an acknowledgement of enforcement."""


@dataclass(frozen=True)
class ClockReading:
    wall: datetime
    monotonic: float


@dataclass(frozen=True)
class LaunchClock:
    """Trusted correlation in the provider's monotonic domain for one launch.

    max_skew bounds project UTC minus extrapolated wall time, in either direction,
    throughout valid_until. It includes sampling error, clock offset, drift and
    suspend behavior. The launch owner must refuse to bind without this guarantee.
    """

    anchor: ClockReading
    max_skew: float
    valid_until: float


@dataclass(frozen=True)
class LocalGrantTarget:
    """Launch-owner association, never constructed from a received command.

    destination.launch identifies this exact sandbox lifetime durably. sandbox_id
    and generation come from that sandbox's local provider, not remote identity.
    The owner retires the adapter before replacing any part of this association.
    """

    key: GrantKey
    destination: GrantDestination
    sandbox_id: str
    generation: object
    max_duration: float


def _finite(value: float) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _utc(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() == timedelta(0)


class LaunchGrantAdapter:
    """One bounded grant lineage, called explicitly by a trusted launch owner.

    This implements the local shape of ApplySandboxNetworkChange, not its service
    authentication. Supplying a TrustedHostBinding confers no authority: only the
    registered target can supply the host generation and clock correlation.
    Calls are serialized with retirement; provider CAS remains authoritative.
    """

    def __init__(
        self,
        target: LocalGrantTarget,
        provider: NetworkControlProvider,
        correlation: LaunchClock,
        clock: Callable[[], ClockReading],
    ) -> None:
        identifiers = (
            target.key.project_id,
            target.key.grant_id,
            target.sandbox_id,
            target.destination.launch.launch_id,
            target.destination.launch.generation,
            target.destination.host_launch.host_id,
            target.destination.host_launch.runner_id,
            target.destination.host_launch.session_id,
        )
        if (
            not all(isinstance(value, str) and 0 < len(value) <= 256 for value in identifiers)
            or type(target.key.workspace_id) is not int
            or target.key.workspace_id < 0
            or target.generation is None
            or not _finite(target.max_duration)
            or target.max_duration <= 0
        ):
            raise GrantBindingError("invalid_target")
        capability, destination = target.destination.capability, target.destination.destination
        if not (
            (
                isinstance(capability, HttpCapability)
                and isinstance(destination, HttpNetworkDestination)
            )
            or (isinstance(capability, NamedTcpCapability) and capability.route == destination)
        ):
            raise GrantBindingError("transport_mismatch")
        if (
            not _utc(correlation.anchor.wall)
            or not _finite(correlation.anchor.monotonic)
            or not _finite(correlation.max_skew)
            or correlation.max_skew < 0
            or not _finite(correlation.valid_until)
            or correlation.valid_until <= correlation.anchor.monotonic
        ):
            raise GrantBindingError("unsafe_clock_correlation")
        self._target = target
        self._provider = provider
        self._correlation = correlation
        self._clock = clock
        self._last = correlation.anchor
        self._retired = False
        self._bindings: dict[str, TrustedHostBinding] = {}
        self._delivered: set[str] = set()
        self._shortened: set[str] = set()
        self._revoking = False
        self._lock = RLock()

    def retire(self) -> None:
        """Forget mappings before replacement; never rebind this adapter."""
        with self._lock:
            self._retired = True
            self._bindings.clear()
            self._delivered.clear()
            self._shortened.clear()

    def _now(self) -> ClockReading:
        if self._retired:
            raise GrantBindingError("retired_binding")
        try:
            reading = self._clock()
            correlation = self._correlation
            elapsed = reading.monotonic - correlation.anchor.monotonic
            deviation = (reading.wall - correlation.anchor.wall).total_seconds() - elapsed
            if (
                not _utc(reading.wall)
                or not _finite(reading.monotonic)
                or reading.monotonic < self._last.monotonic
                or reading.wall < self._last.wall
                or reading.monotonic >= correlation.valid_until
                or abs(deviation) > correlation.max_skew
            ):
                raise ValueError
        except Exception as error:
            self.retire()
            raise GrantBindingError("unsafe_clock") from error
        self._last = reading
        return reading

    def bind(self, intent: NetworkIntent) -> TrustedHostBinding:
        """Resolve immutable command values using only the registered local target."""
        with self._lock:
            now = self._now()
            if intent.key != self._target.key or intent.destination != self._target.destination:
                raise GrantBindingError("target_mismatch")
            if (
                not all(
                    isinstance(value, str) and 0 < len(value) <= 256
                    for value in (intent.operation_id, intent.request_id)
                )
                or type(intent.expected_version) is not int
                or not 0 <= intent.expected_version < 2**63 - 1
            ):
                raise GrantBindingError("invalid_command")
            if self._revoking and intent.expires_at is not None:
                raise GrantBindingError("terminal_binding")
            saved = self._bindings.get(intent.operation_id)
            if saved is not None:
                if saved.intent != intent:
                    raise GrantBindingError("conflicting_command")
                self._unexpired(saved, now)
                return saved
            approvals = [item for item in self._bindings.values() if item.intent.expires_at]
            if (
                intent.expires_at is None
                and len(self._bindings) - len(approvals) >= MAX_WITHDRAWAL_IDS
            ):
                raise GrantBindingError("withdrawal_history_full")
            if intent.expires_at is not None and (
                len(approvals) >= MAX_REQUEST_IDS
                or any(item.intent.request_id == intent.request_id for item in approvals)
            ):
                raise GrantBindingError("request_history_full_or_reused")
            deadline = None
            shortened = False
            if intent.expires_at is not None:
                if not _utc(intent.expires_at):
                    raise GrantBindingError("unsafe_deadline")
                correlation = self._correlation
                # Round each conversion down so floating point cannot extend access.
                duration = math.nextafter(
                    (intent.expires_at - correlation.anchor.wall).total_seconds(), -math.inf
                )
                deadline = math.nextafter(correlation.anchor.monotonic + duration, -math.inf)
                deadline = math.nextafter(deadline - correlation.max_skew, -math.inf)
                provider_limit = math.nextafter(
                    now.monotonic + self._target.max_duration, -math.inf
                )
                shortened = provider_limit < deadline
                deadline = min(deadline, provider_limit)
                if not _finite(deadline) or deadline > correlation.valid_until:
                    raise GrantBindingError("unsafe_deadline")
            change = NetworkGrantChange(
                self._target.destination.host_launch,
                self._target.destination.destination,
                self._target.generation,
                intent.expected_version,
                deadline,
            )
            bound_expires_at = None
            if deadline is not None:
                assert intent.expires_at is not None
                # Attest no later than the earliest project-time expiry within the skew bound.
                bound_expires_at = min(
                    intent.expires_at,
                    self._correlation.anchor.wall
                    + timedelta(
                        seconds=deadline
                        - self._correlation.anchor.monotonic
                        - self._correlation.max_skew
                    ),
                )
            binding = TrustedHostBinding(intent, change, bound_expires_at)
            self._unexpired(binding, now)
            self._bindings[intent.operation_id] = binding
            if shortened:
                self._shortened.add(intent.operation_id)
            self._revoking = intent.expires_at is None
            return binding

    @staticmethod
    def _unexpired(binding: TrustedHostBinding, now: ClockReading) -> None:
        deadline = binding.change.expires_at
        if deadline is not None and (
            now.monotonic >= deadline
            or binding.intent.expires_at is None
            or now.wall >= binding.intent.expires_at
        ):
            raise GrantBindingError("expired_grant")

    def _apply(
        self, binding: TrustedHostBinding, *, inspect_only: bool = False
    ) -> NetworkGrantObservation | None:
        before = self._now()
        operation_id = binding.intent.operation_id
        duplicate = inspect_only or operation_id in self._delivered
        self._delivered.add(operation_id)
        observed = (
            self._provider.inspect(binding.change.launch, binding.change.destination)
            if duplicate
            else self._provider.change(binding.change)
        )
        after = self._now()
        if not inspect_only:
            self._unexpired(binding, after)
        if observed is None:
            return None
        if (
            observed.launch != self._target.destination.host_launch
            or observed.destination != self._target.destination.destination
            or observed.grant.generation is not self._target.generation
            or observed.grant.closed
        ):
            self.retire()
            return None
        if not _finite(observed.observed_at) or not (
            before.monotonic <= observed.observed_at <= after.monotonic
        ):
            return None
        return observed

    def apply_sandbox_network_change(
        self, intent: NetworkIntent, binding: TrustedHostBinding
    ) -> NetworkGrantObservation | None:
        """Use fresh provider evidence; lost replies never become a success cache."""
        with self._lock:
            trusted = self.bind(intent)
            if binding != trusted or binding.change.generation is not self._target.generation:
                raise GrantBindingError("unverified_binding")
            try:
                capabilities_method = getattr(self._provider, "capabilities", None)
                if not callable(capabilities_method):
                    return None
                capabilities = capabilities_method(trusted.change.launch)
                if not isinstance(capabilities, NetworkControlCapabilities):
                    return None
                supported = (
                    capabilities.http
                    if isinstance(intent.destination.capability, HttpCapability)
                    else capabilities.named_tcp
                )
                if not supported:
                    return None
                observed = self._apply(trusted)
                # Project evidence cannot represent a provider-capped expiry yet.
                if intent.operation_id in self._shortened:
                    return None
                return observed if change_confirmed(trusted.change, observed) else None
            except (TimeoutError, ConnectionError, NotImplementedError):
                return None

    def inspect_sandbox_network_change(
        self, intent: NetworkIntent, binding: TrustedHostBinding
    ) -> NetworkGrantObservation | None:
        """Inspect the saved target once, including an approval being withdrawn."""
        with self._lock:
            self._now()
            trusted = self._bindings.get(intent.operation_id)
            if (
                trusted is None
                or trusted.intent != intent
                or binding != trusted
                or binding.change.generation is not self._target.generation
            ):
                raise GrantBindingError("unverified_binding")
            if not callable(getattr(self._provider, "inspect", None)):
                return None
            try:
                return self._apply(trusted, inspect_only=True)
            except (TimeoutError, ConnectionError, NotImplementedError):
                return None
