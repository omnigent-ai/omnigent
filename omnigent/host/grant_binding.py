"""Inactive launch-owner adapter; no authentication, transport or project writes."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from threading import RLock

from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlCapabilities,
    NetworkControlProvider,
    NetworkGrantChange,
    NetworkGrantObservation,
    change_confirmed,
)
from omnigent.inner.egress.grants import GrantSnapshot
from omnigent.planes.grant_decisions import HttpCapability, NamedTcpCapability
from omnigent.planes.grant_operations import (
    MAX_EXPIRY_SHORTENING_US,
    MAX_REQUEST_IDS,
    GrantDestination,
    GrantKey,
    NetworkIntent,
    TrustedHostBinding,
    TrustedRevokeEvidence,
    compare_grant_expiry,
)

MAX_WITHDRAWAL_IDS = 32
MAX_ACKNOWLEDGEMENT_SLACK_US = MAX_EXPIRY_SHORTENING_US
_MICROSECONDS = 1_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class GrantBindingError(ValueError):
    """This attempt was refused locally; this says nothing about earlier delivery."""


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
    max_skew: float | None
    valid_until: float
    project_clock_bound_us: int | None = None


@dataclass(frozen=True)
class TrustedUtcObservation:
    """UTC epoch microseconds from one actual owner observation, not authority."""

    earliest_us: int
    latest_us: int
    expires_at_us: int | None
    host_clock_bound_us: int
    latest_expiry_us: int | None = None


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
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() == timedelta(0)
    )


def _utc_microseconds(value: datetime) -> int:
    elapsed = value - _EPOCH
    return (elapsed.days * 86400 + elapsed.seconds) * _MICROSECONDS + elapsed.microseconds


def _ceiling(value: Fraction) -> int:
    return -(-value.numerator // value.denominator)


def _float_down(value: Fraction) -> float:
    rounded = float(value)
    return math.nextafter(rounded, -math.inf) if Fraction(rounded) > value else rounded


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
        correlation: LaunchClock | None,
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
        if correlation is not None and not isinstance(correlation, LaunchClock):
            raise GrantBindingError("unsafe_clock_correlation")
        if correlation is not None and correlation.max_skew is None:
            correlation = None
        if correlation is not None and (
            correlation.max_skew is None
            or not isinstance(correlation.anchor, ClockReading)
            or not _utc(correlation.anchor.wall)
            or not _finite(correlation.anchor.monotonic)
            or not _finite(correlation.max_skew)
            or correlation.max_skew < 0
            or not _finite(correlation.valid_until)
            or correlation.valid_until <= correlation.anchor.monotonic
        ):
            raise GrantBindingError("unsafe_clock_correlation")
        if (
            correlation is not None
            and correlation.project_clock_bound_us is not None
            and (
                type(correlation.project_clock_bound_us) is not int
                or not 0 <= correlation.project_clock_bound_us < 2**63
            )
        ):
            raise GrantBindingError("invalid_project_clock_guarantee")
        self._target = target
        self._provider = provider
        self._correlation = correlation
        self._clock = clock
        self._last = correlation.anchor if correlation else None
        self._clock_failed = False
        self._last_observation: tuple[str, NetworkGrantObservation, bool] | None = None
        self._retired = False
        self._bindings: dict[str, TrustedHostBinding] = {}
        self._delivered: set[str] = set()
        self._revoking = False
        self._lock = RLock()

    def retire(self) -> None:
        """Forget mappings before replacement; never rebind this adapter."""
        with self._lock:
            self._retired = True
            self._bindings.clear()
            self._delivered.clear()
            self._last_observation = None

    @property
    def host_clock_bound_us(self) -> int:
        """Round the explicitly guaranteed host uncertainty upward."""
        if self._clock_failed or self._correlation is None or self._correlation.max_skew is None:
            raise GrantBindingError("host_clock_guarantee_unavailable")
        return _ceiling(Fraction(self._correlation.max_skew) * _MICROSECONDS)

    def _utc_center_us(self, monotonic: float) -> Fraction:
        correlation = self._correlation
        if correlation is None or correlation.max_skew is None:
            raise GrantBindingError("host_clock_guarantee_unavailable")
        if (
            not _finite(monotonic)
            or not correlation.anchor.monotonic <= monotonic < correlation.valid_until
        ):
            raise GrantBindingError("observation_outside_clock_window")
        return (
            Fraction(_utc_microseconds(correlation.anchor.wall))
            + (Fraction(monotonic) - Fraction(correlation.anchor.monotonic)) * _MICROSECONDS
        )

    def _utc_interval(self, monotonic: float) -> tuple[int, int]:
        center = self._utc_center_us(monotonic)
        correlation = self._correlation
        assert correlation is not None and correlation.max_skew is not None
        spread = Fraction(correlation.max_skew) * _MICROSECONDS
        return (center - spread).__floor__(), _ceiling(center + spread)

    def _now(self) -> ClockReading:
        if self._retired:
            raise GrantBindingError("retired_binding")
        if self._correlation is None:
            raise GrantBindingError("host_clock_guarantee_unavailable")
        if self._clock_failed:
            raise GrantBindingError("host_clock_guarantee_unavailable")
        try:
            reading = self._clock()
            correlation = self._correlation
            assert self._last is not None and correlation.max_skew is not None
            elapsed = Fraction(reading.monotonic) - Fraction(correlation.anchor.monotonic)
            deviation = (
                Fraction(
                    _utc_microseconds(reading.wall) - _utc_microseconds(correlation.anchor.wall),
                    _MICROSECONDS,
                )
                - elapsed
            )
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
            self._clock_failed = True
            self._last_observation = None
            raise GrantBindingError("host_clock_guarantee_unavailable") from error
        self._last = reading
        return reading

    def _optional_now(self) -> ClockReading | None:
        try:
            return self._now()
        except GrantBindingError:
            return None

    def bind(self, intent: NetworkIntent) -> TrustedHostBinding:
        """Resolve immutable command values using only the registered local target."""
        with self._lock:
            if self._retired:
                raise GrantBindingError("retired_binding")
            now = self._now() if intent.expires_at is not None else self._optional_now()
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
                if now is not None:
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
            if intent.expires_at is not None:
                if not _utc(intent.expires_at):
                    raise GrantBindingError("unsafe_deadline")
                correlation = self._correlation
                assert (
                    correlation is not None
                    and correlation.max_skew is not None
                    and now is not None
                )
                if correlation.project_clock_bound_us is None:
                    raise GrantBindingError("project_clock_guarantee_unavailable")
                duration = Fraction(
                    _utc_microseconds(intent.expires_at)
                    - _utc_microseconds(correlation.anchor.wall),
                    _MICROSECONDS,
                )
                requested = (
                    Fraction(correlation.anchor.monotonic)
                    + duration
                    - Fraction(correlation.max_skew)
                    - Fraction(correlation.project_clock_bound_us, _MICROSECONDS)
                )
                provider_limit = Fraction(now.monotonic) + Fraction(self._target.max_duration)
                deadline = _float_down(min(requested, provider_limit))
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
                assert now is not None
                correlation = self._correlation
                assert correlation is not None and correlation.project_clock_bound_us is not None
                # The project contract takes a nominal UTC center, not an earliest bound.
                nominal_us = self._utc_center_us(deadline).__floor__()
                uncertainty = self.host_clock_bound_us + correlation.project_clock_bound_us
                compared = compare_grant_expiry(
                    intent.expires_at,
                    nominal_us - uncertainty,
                    nominal_us + uncertainty,
                    now.wall,
                    host_clock_bound_us=self.host_clock_bound_us,
                    project_clock_bound_us=correlation.project_clock_bound_us,
                )
                if compared.refusal is not None:
                    raise GrantBindingError(
                        "deadline_outside_tolerance"
                        if compared.refusal == "expiry_outside_tolerance"
                        else compared.refusal
                    )
                bound_expires_at = _EPOCH + timedelta(microseconds=nominal_us)
            host_bound = None
            if self._correlation is not None and not self._clock_failed:
                host_bound = self.host_clock_bound_us
            binding = TrustedHostBinding(intent, change, bound_expires_at, host_bound)
            if now is not None:
                self._unexpired(binding, now)
            self._bindings[intent.operation_id] = binding
            self._revoking = intent.expires_at is None
            return binding

    def _unexpired(self, binding: TrustedHostBinding, now: ClockReading) -> None:
        deadline = binding.change.expires_at
        if deadline is not None and (
            now.monotonic >= deadline
            or binding.intent.expires_at is None
            or now.wall >= binding.intent.expires_at
            or binding.bound_expires_at is None
            or self._utc_interval(deadline)[0] <= self._utc_interval(now.monotonic)[1]
        ):
            raise GrantBindingError("expired_grant")

    def _apply(
        self, binding: TrustedHostBinding, *, inspect_only: bool = False
    ) -> NetworkGrantObservation | None:
        needs_clock = binding.change.expires_at is not None and not inspect_only
        before = self._now() if needs_clock else self._optional_now()
        if needs_clock:
            assert before is not None
            self._unexpired(binding, before)
        operation_id = binding.intent.operation_id
        duplicate = inspect_only or operation_id in self._delivered
        self._delivered.add(operation_id)
        self._last_observation = None
        try:
            observed = (
                self._provider.inspect(binding.change.launch, binding.change.destination)
                if duplicate
                else self._provider.change(binding.change)
            )
            after = self._now() if needs_clock else self._optional_now()
            if needs_clock:
                assert after is not None
                self._unexpired(binding, after)
            if observed is None:
                return None
            if not isinstance(observed, NetworkGrantObservation) or not isinstance(
                observed.grant, GrantSnapshot
            ):
                return None
            if observed.last_change is not None and not isinstance(
                observed.last_change, NetworkGrantChange
            ):
                return None
            if (
                observed.launch != self._target.destination.host_launch
                or observed.destination != self._target.destination.destination
                or observed.grant.generation is not self._target.generation
                or observed.grant.closed
            ):
                self.retire()
                return None
            if not _finite(observed.observed_at):
                return None
            clock_proven = (
                before is not None
                and after is not None
                and before.monotonic <= observed.observed_at <= after.monotonic
            )
            self._last_observation = (operation_id, observed, clock_proven)
            if not clock_proven:
                return None
            return observed

        except Exception as error:
            # The provider may have applied before its reply or our validation failed.
            self._last_observation = None
            raise ConnectionError("network_change_outcome_unknown") from error

    def apply_sandbox_network_change(
        self, intent: NetworkIntent, binding: TrustedHostBinding
    ) -> NetworkGrantObservation | None:
        """Use fresh evidence; local binding refusals propagate before dispatch.

        A project caller may already have reserved a pending withdrawal receipt.
        Retirement neither cancels that receipt nor proves earlier access closed.
        """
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
                return observed if change_confirmed(trusted.change, observed) else None
            except (TimeoutError, ConnectionError, NotImplementedError):
                return None

    def inspect_sandbox_network_change(
        self, intent: NetworkIntent, binding: TrustedHostBinding
    ) -> NetworkGrantObservation | None:
        """Inspect once; retired or unverified local bindings raise GrantBindingError."""
        with self._lock:
            if self._retired:
                raise GrantBindingError("retired_binding")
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

    def export_observation_interval(
        self,
        intent: NetworkIntent,
        binding: TrustedHostBinding,
        observation: NetworkGrantObservation,
    ) -> TrustedUtcObservation:
        """Pure export from the retained correlation and last actual provider receipt.

        This neither samples clocks nor performs I/O. The receiving project must
        establish its own clock guarantee, freshness, authority and confirmation.
        """
        with self._lock:
            bound = self.host_clock_bound_us
            clock_proven = self._validate_captured_observation(intent, binding, observation)
            if not clock_proven:
                raise GrantBindingError("unverified_observation")
            earliest, latest = self._utc_interval(observation.observed_at)
            expires, latest_expiry = (
                (None, None)
                if observation.grant.expires_at is None
                else self._utc_interval(observation.grant.expires_at)
            )
            return TrustedUtcObservation(earliest, latest, expires, bound, latest_expiry)

    def _validate_captured_observation(
        self,
        intent: NetworkIntent,
        binding: TrustedHostBinding,
        observation: NetworkGrantObservation,
    ) -> bool:
        if self._retired:
            raise GrantBindingError("retired_binding")
        saved = self._bindings.get(intent.operation_id)
        captured = self._last_observation
        if (
            saved is None
            or saved.intent != intent
            or saved != binding
            or binding.change.generation is not self._target.generation
            or captured is None
            or captured[0] != intent.operation_id
            or captured[1] is not observation
        ):
            raise GrantBindingError("unverified_observation")
        change = binding.change
        if (
            observation.launch != change.launch
            or observation.destination != change.destination
            or observation.grant.generation is not change.generation
            or observation.grant.closed
            or observation.last_change != change
            or observation.last_change is None
            or observation.last_change.generation is not change.generation
            or observation.grant.version != change.expected_version + 1
            or observation.grant.expires_at != change.expires_at
        ):
            raise GrantBindingError("unrelated_observation")
        return captured[2]

    def export_revoke_evidence(
        self,
        intent: NetworkIntent,
        binding: TrustedHostBinding,
        *,
        revision: int,
        pending_operation: str,
    ) -> TrustedRevokeEvidence:
        """Export only conditional removal evidence, without claiming UTC trust."""
        with self._lock:
            if self._last_observation is None:
                raise GrantBindingError("unverified_observation")
            observed = self._last_observation[1]
            self._validate_captured_observation(intent, binding, observed)
            if intent.expires_at is None or not change_confirmed(binding.change, observed):
                raise GrantBindingError("unrelated_observation")
            return TrustedRevokeEvidence(revision, pending_operation, binding, observed)
