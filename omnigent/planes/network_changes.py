"""Dormant network-change transport; no registration, storage or runtime caller."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.datastructures import Headers

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.host.network_control import HttpNetworkDestination
from omnigent.inner.egress.grants import _destination
from omnigent.planes.grant_decisions import HttpCapability
from omnigent.planes.grant_operations import GrantDestination, GrantKey, _clock_tolerance
from omnigent.planes.grant_operations import NetworkIntent as ProjectNetworkIntent
from omnigent.planes.handlers import PlaneAuth
from omnigent.planes.http_client import _HttpPlaneClient
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry, tenant_scope_workspace_id
from omnigent.runner.transports.ws_tunnel.transport import CANCEL_ON_ABANDON, WSTunnelTransport

NETWORK_CHANGE_PATH = "/internal/v1/sandbox-network-changes"
NETWORK_CHANGE_CAPABILITY = "sandbox_network_change_v2"
NETWORK_CHANGE_BYTES = 128 * 1024
NETWORK_CHANGE_TIMEOUT = 5.0
_MAX_WIRE_US = 2**63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("UTC required")
    return value


def _utc_us(value: datetime) -> int:
    return (_utc(value) - _EPOCH) // timedelta(microseconds=1)


def utc_microsecond_interval(earliest_ns: int, latest_ns: int) -> tuple[int, int]:
    """Round already trusted UTC nanosecond endpoints outwards, without floats."""
    if (
        type(earliest_ns) is not int
        or type(latest_ns) is not int
        or earliest_ns > latest_ns
        or not -_MAX_WIRE_US * 1000 <= earliest_ns <= latest_ns <= _MAX_WIRE_US * 1000
    ):
        raise ValueError("Invalid UTC interval")
    return earliest_ns // 1000, -(-latest_ns // 1000)


@dataclass(frozen=True)
class TrustedClockGuarantee:
    """Validated runtime assurance, supplied outside JSON by the clock owner.

    The error includes correlation, sampling, drift, corrections and suspension
    throughout this UTC validity window. Constructing this value proves nothing.
    """

    error_us: int
    valid_from_us: int
    valid_until_us: int


def _valid_guarantee(guarantee: TrustedClockGuarantee | None) -> bool:
    return (
        isinstance(guarantee, TrustedClockGuarantee)
        and all(
            type(value) is int and -_MAX_WIRE_US <= value <= _MAX_WIRE_US
            for value in (guarantee.error_us, guarantee.valid_from_us, guarantee.valid_until_us)
        )
        and guarantee.error_us >= 0
        and guarantee.valid_from_us <= guarantee.valid_until_us
    )


def _call_window(
    start: datetime, end: datetime, guarantee: TrustedClockGuarantee | None
) -> tuple[int, int] | None:
    if not _valid_guarantee(guarantee) or guarantee is None:
        return None
    try:
        first, last = _utc_us(start), _utc_us(end)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None
    lower, upper = first - guarantee.error_us, last + guarantee.error_us
    if first > last or not guarantee.valid_from_us <= lower <= upper <= guarantee.valid_until_us:
        return None
    return lower, upper


def _clock_sample(
    clock: Callable[[], datetime], guarantee: TrustedClockGuarantee | None
) -> datetime | None:
    if not _valid_guarantee(guarantee):
        return None
    try:
        reading = clock()
        return reading if _call_window(reading, reading, guarantee) is not None else None
    except (
        ArithmeticError,
        AttributeError,
        LookupError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        return None


class UnsupportedNetworkChangeVersion(ValueError):
    """An unmounted ingress must map this refusal to unsupported, never downgrade."""


def _require_wire_version(body: bytes | bytearray) -> None:
    try:
        payload = json.loads(body)
    except RecursionError as error:
        raise ValueError("Network change JSON nesting exceeds decoder limits") from error
    envelopes = [payload]
    if isinstance(payload, dict) and "request" in payload:
        envelopes.append(payload["request"])
    for envelope in envelopes:
        if not isinstance(envelope, dict) or type(envelope.get("version")) is not int:
            raise ValueError("Missing or malformed network change version")
        if envelope["version"] != 2:
            raise UnsupportedNetworkChangeVersion("Unsupported network change version")


@dataclass(frozen=True)
class WireNetworkIntent:
    """Frozen six-field wire contract, independent of project-state evolution."""

    key: GrantKey
    operation_id: str
    request_id: str
    destination: GrantDestination
    expected_version: int
    expires_at: datetime | None

    def __post_init__(self) -> None:
        _bounded_intent(self)


def _bounded_intent(intent: WireNetworkIntent) -> WireNetworkIntent:
    target = intent.destination
    identifiers = (
        intent.key.project_id,
        intent.key.grant_id,
        intent.operation_id,
        intent.request_id,
        target.launch.launch_id,
        target.launch.generation,
        target.host_launch.host_id,
        target.host_launch.session_id,
        target.host_launch.runner_id,
    )
    if any(not isinstance(value, str) or not 0 < len(value) <= 256 for value in identifiers):
        raise ValueError("Invalid identifier")
    if type(intent.key.workspace_id) is not int or intent.key.workspace_id < 0:
        raise ValueError("Invalid workspace")
    if type(intent.expected_version) is not int or not 0 <= intent.expected_version < 2**63 - 1:
        raise ValueError("Invalid conditional version")
    destination = target.destination
    if _destination(destination.host, destination.port) != (destination.host, destination.port):
        raise ValueError("Noncanonical destination")
    if isinstance(target.capability, HttpCapability):
        rules = target.capability.rules
        if not 0 < len(rules) <= 16 or not isinstance(destination, HttpNetworkDestination):
            raise ValueError("Invalid HTTP capability")
        for rule in rules:
            if (
                rule.host_pattern != destination.host
                or rule.port != destination.port
                or not 0 < len(rule.path_pattern) <= 1024
                or not 0 < len(rule.methods) <= 16
                or any(not 0 < len(method) <= 32 for method in rule.methods)
                or any(
                    pattern is not None and len(pattern) > 256
                    for pattern in (rule.grpc_service_pattern, rule.grpc_method_pattern)
                )
            ):
                raise ValueError("Invalid HTTP rule")
    else:
        route = target.capability.route
        if (
            route != destination
            or not 0 < len(route.name) <= 256
            or len(route.allowed_cidrs) > 16
            or any(len(cidr) > 64 for cidr in route.allowed_cidrs)
        ):
            raise ValueError("Invalid named TCP capability")
    if intent.expires_at is not None:
        _utc(intent.expires_at)
    return intent


def project_intent_to_wire(intent: ProjectNetworkIntent) -> WireNetworkIntent:
    """Project only frozen fields; retain the original intent for trusted fencing."""
    return WireNetworkIntent(
        key=intent.key,
        operation_id=intent.operation_id,
        request_id=intent.request_id,
        destination=intent.destination,
        expected_version=intent.expected_version,
        expires_at=intent.expires_at,
    )


class _WireValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class NetworkChangeRequest(_WireValue):
    version: Literal[2] = 2
    attempt_id: str = Field(min_length=1, max_length=256)
    action: Literal["apply", "inspect"]
    intent: WireNetworkIntent

    _validate_intent = field_validator("intent")(_bounded_intent)


class NetworkChangeEvidence(_WireValue):
    """Launch-owner-validated evidence; all wire times are conservative UTC."""

    accepted: WireNetworkIntent
    resulting_version: int = Field(ge=1, le=2**63 - 1)
    observed_earliest: int = Field(ge=-_MAX_WIRE_US, le=_MAX_WIRE_US)
    observed_latest: int = Field(ge=-_MAX_WIRE_US, le=_MAX_WIRE_US)
    remaining_access: Literal["none", "grant", "independent", "unknown"]
    effective_expires_at: datetime | None
    affected_traffic_stopped: bool

    _validate_intent = field_validator("accepted")(_bounded_intent)

    @model_validator(mode="after")
    def ordered_interval(self) -> NetworkChangeEvidence:
        if self.observed_earliest > self.observed_latest:
            raise ValueError("Reversed observation interval")
        return self

    @field_validator("effective_expires_at")
    @classmethod
    def utc_expiry(cls, value: datetime | None) -> datetime | None:
        return _utc(value) if value is not None else None


class NetworkChangeReply(_WireValue):
    version: Literal[2] = 2
    request: NetworkChangeRequest
    outcome: Literal[
        "observed",
        "unsupported",
        "rejected",
        "no_tunnel",
        "unconfirmed",
        "clock_bound_unavailable",
    ]
    evidence: NetworkChangeEvidence | None = None


def _checked_reply(
    request: NetworkChangeRequest,
    reply: NetworkChangeReply,
    not_before: datetime,
    now: datetime,
    clock_guarantee: TrustedClockGuarantee | None,
) -> NetworkChangeReply:
    if reply.version != 2 or reply.request.version != 2:
        return _reply(request, "unsupported" if request.action == "inspect" else "unconfirmed")
    if reply.request != request:
        return _reply(request, "unconfirmed")
    evidence = reply.evidence
    if reply.outcome != "observed":
        return reply if evidence is None else _reply(request, "unconfirmed")
    window = _call_window(not_before, now, clock_guarantee)
    if (
        evidence is None
        or replace(request.intent, expires_at=evidence.accepted.expires_at) != evidence.accepted
        or evidence.resulting_version != request.intent.expected_version + 1
        or window is None
        or not window[0] <= evidence.observed_earliest <= evidence.observed_latest <= window[1]
    ):
        return _reply(request, "unconfirmed")
    deadline = request.intent.expires_at
    accepted = evidence.accepted.expires_at
    if deadline is not None:
        valid = (
            accepted is not None
            and window[1] < _utc_us(accepted) <= _utc_us(deadline)
            and evidence.effective_expires_at == accepted
            and evidence.remaining_access == "grant"
        )
    else:
        valid = (
            accepted is None
            and evidence.effective_expires_at is None
            and (
                evidence.remaining_access == "independent"
                or (evidence.remaining_access == "none" and evidence.affected_traffic_stopped)
            )
        )
    return reply if valid else _reply(request, "unconfirmed")


def confirms_network_change(
    current: WireNetworkIntent,
    request: NetworkChangeRequest,
    reply: NetworkChangeReply,
    *,
    not_before: datetime,
    now: datetime,
    clock_guarantee: TrustedClockGuarantee | None,
) -> bool:
    """Check exact fresh evidence; the project must separately recheck authority."""
    evidence = reply.evidence
    return (
        request.intent == current
        and evidence is not None
        and evidence.accepted == current
        and _checked_reply(request, reply, not_before, now, clock_guarantee).outcome == "observed"
    )


def _reply(request: NetworkChangeRequest, outcome: str) -> NetworkChangeReply:
    return NetworkChangeReply.model_validate({"request": request, "outcome": outcome})


def _expired(
    request: NetworkChangeRequest, now: datetime, guarantee: TrustedClockGuarantee | None
) -> bool:
    deadline = request.intent.expires_at
    window = _call_window(now, now, guarantee)
    return window is None or (deadline is not None and window[1] >= _utc_us(deadline))


async def _send_once(
    client: httpx.AsyncClient,
    request: NetworkChangeRequest,
    *,
    headers: dict[str, str] | None = None,
    extensions: dict[str, object] | None = None,
    clock: Callable[[], datetime] = _now,
    clock_guarantee: TrustedClockGuarantee | None = None,
) -> NetworkChangeReply:
    not_before = _clock_sample(clock, clock_guarantee)
    if not_before is None and request.intent.expires_at is not None:
        return _reply(request, "clock_bound_unavailable")
    if not_before is not None and _expired(request, not_before, clock_guarantee):
        return _reply(request, "rejected")
    body = request.model_dump_json().encode()
    if len(body) > NETWORK_CHANGE_BYTES:
        return _reply(request, "rejected")
    try:
        async with asyncio.timeout(NETWORK_CHANGE_TIMEOUT):
            async with client.stream(
                "POST",
                NETWORK_CHANGE_PATH,
                content=body,
                headers={"content-type": "application/json", **(headers or {})},
                extensions=extensions,
                follow_redirects=False,
            ) as response:
                if response.status_code in (404, 405, 501):
                    return _reply(request, "unsupported")
                if response.status_code in (401, 403, 422):
                    return _reply(request, "rejected")
                if response.status_code != 200:
                    return _reply(request, "unconfirmed")
                received = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(received) + len(chunk) > NETWORK_CHANGE_BYTES:
                        return _reply(request, "unconfirmed")
                    received.extend(chunk)
                _require_wire_version(received)
                reply = NetworkChangeReply.model_validate_json(received)
                if not_before is None:
                    return _reply(request, "unconfirmed")
                now = _clock_sample(clock, clock_guarantee)
                if now is None or _expired(request, now, clock_guarantee):
                    return _reply(request, "unconfirmed")
                return _checked_reply(request, reply, not_before, now, clock_guarantee)
    except (NotImplementedError, UnsupportedNetworkChangeVersion):
        return _reply(request, "unsupported" if request.action == "inspect" else "unconfirmed")
    except (httpx.RequestError, TimeoutError, ConnectionError, ValueError):
        return _reply(request, "unconfirmed")


class HttpNetworkChanges(_HttpPlaneClient):
    """One authenticated, host-keyed attempt; injected transports must not retry."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "http://session-plane",
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = _now,
        clock_guarantee: TrustedClockGuarantee | None = None,
    ) -> None:
        super().__init__(token=token, base_url=base_url, transport=transport)
        self._wall_clock = clock
        self._clock_guarantee = clock_guarantee

    async def send(self, request: NetworkChangeRequest) -> NetworkChangeReply:
        return await _send_once(
            self._client,
            request,
            headers={OMNIGENT_SLICE_KEY_HEADER: request.intent.destination.host_launch.host_id},
            clock=self._wall_clock,
            clock_guarantee=self._clock_guarantee,
        )


@dataclass(frozen=True)
class AuthenticatedProjectService:
    """Trusted ingress scope, established after service auth; never decoded from JSON."""

    workspace_id: int
    project_id: str


@dataclass(frozen=True)
class RunnerNetworkTarget:
    """Exact binding returned by one trusted keyed lookup, with no fallback."""

    key: GrantKey
    destination: GrantDestination
    owner_id: str


class SessionNetworkChangeReceiver:
    """Explicitly constructed only; service auth precedes parsing and target lookup."""

    def __init__(
        self,
        auth: PlaneAuth,
        registry: TunnelRegistry,
        lookup: Callable[[WireNetworkIntent], RunnerNetworkTarget | None],
        *,
        clock: Callable[[], datetime] = _now,
        clock_guarantee: TrustedClockGuarantee | None = None,
    ) -> None:
        self._auth, self._registry, self._lookup, self._clock = auth, registry, lookup, clock
        self._clock_guarantee = clock_guarantee

    async def receive(
        self, context: AuthenticatedProjectService, headers: Headers, body: bytes
    ) -> NetworkChangeReply:
        if not self._auth.authenticate(headers):
            raise PermissionError("Service authentication required")
        if len(body) > NETWORK_CHANGE_BYTES:
            raise ValueError("Network change too large")
        _require_wire_version(body)
        request = NetworkChangeRequest.model_validate_json(body)
        intent = request.intent
        now = _clock_sample(self._clock, self._clock_guarantee)
        if (
            context.workspace_id != intent.key.workspace_id
            or context.project_id != intent.key.project_id
        ):
            return _reply(request, "rejected")
        if now is None and intent.expires_at is not None:
            return _reply(request, "clock_bound_unavailable")
        if now is not None and _expired(request, now, self._clock_guarantee):
            return _reply(request, "rejected")
        target = self._lookup(intent)
        if target is None or target.key != intent.key or target.destination != intent.destination:
            return _reply(request, "rejected")
        connection = self._registry.get(target.destination.host_launch.runner_id)
        if connection is None:
            return _reply(request, "no_tunnel")
        if (
            not target.owner_id
            or connection.owner != target.owner_id
            or tenant_scope_workspace_id(connection.workspace_id)
            != tenant_scope_workspace_id(context.workspace_id)
        ):
            return _reply(request, "rejected")
        if NETWORK_CHANGE_CAPABILITY not in connection.hello.capabilities:
            return _reply(request, "unsupported")
        async with httpx.AsyncClient(
            base_url="http://runner",
            transport=WSTunnelTransport(self._registry, connection.runner_id),
            trust_env=False,
        ) as client:
            reply = await _send_once(
                client,
                request,
                extensions={
                    "runner_tunnel_generation": connection.generation,
                    CANCEL_ON_ABANDON: True,
                },
                clock=self._clock,
                clock_guarantee=self._clock_guarantee,
            )
        if self._registry.get(connection.runner_id) is not connection:
            return _reply(request, "unconfirmed")
        return reply


@dataclass(frozen=True)
class TrustedLaunchTiming:
    """No-I/O preflight from the retained local binding, never decoded from JSON.

    Expiry bounds enclose the actual retained host deadline in UTC nanoseconds.
    The project guarantee comes from authenticated runtime assurance metadata.
    """

    intent: WireNetworkIntent
    project_clock: TrustedClockGuarantee
    expiry_earliest_ns: int | None
    expiry_latest_ns: int | None


def _launch_expiry(
    request: NetworkChangeRequest,
    timing: TrustedLaunchTiming,
    host_clock: TrustedClockGuarantee | None,
    now: datetime,
) -> tuple[bool, int | None]:
    window = _call_window(now, now, host_clock)
    project_clock = timing.project_clock
    if timing.intent != request.intent or window is None or host_clock is None:
        return False, None
    deadline = request.intent.expires_at
    if deadline is None:
        return timing.expiry_earliest_ns is None and timing.expiry_latest_ns is None, None
    if (
        not _valid_guarantee(project_clock)
        or not project_clock.valid_from_us
        <= window[0]
        <= window[1]
        <= project_clock.valid_until_us
    ):
        return False, None
    try:
        if timing.expiry_earliest_ns is None or timing.expiry_latest_ns is None:
            return False, None
        earliest, latest = utc_microsecond_interval(
            timing.expiry_earliest_ns, timing.expiry_latest_ns
        )
    except ValueError:
        return False, None
    approved = _utc_us(deadline)
    tolerance = _clock_tolerance(host_clock.error_us, project_clock.error_us)
    if tolerance is None:
        return False, None
    valid = (
        window[1] < earliest <= latest <= approved
        and latest <= host_clock.valid_until_us
        and (request.action == "inspect" or approved - earliest <= tolerance)
    )
    return valid, earliest


class NetworkChangeLaunchOwner(Protocol):
    """Injected launch authority; no provider adapter is implemented here.

    Bind the full trusted target, exact provider capability and local generation.
    Serialize operation-ID deduplication across all pods for the grant lifetime;
    reject conflicting reuse, retain at most 32 approvals plus one revocation,
    never evict history to regain capacity, reserve revocation,
    and fence approvals after revocation. Retire on any launch replacement.
    Apply at most once with min(original deadline, provider limit); refuse expiry.
    Preserve that deadline on duplicates and return only fresh inspected evidence.
    Inspect is one explicit read of the same command, never a resend or polling.
    Keep provider identities and monotonic times local; validate clock correlation,
    effective access and stream closure before returning conservative UTC evidence.
    Without trusted UTC, allow only an exact authorized withdrawal once under the
    existing operation/version deduplication. Preserve the original local expiry;
    return pending without inventing UTC evidence or acknowledging closed state.
    """

    target: RunnerNetworkTarget

    def timing_for(self, request: NetworkChangeRequest) -> TrustedLaunchTiming | None:
        """Return existing binding/clock metadata with no I/O or deadline reset.

        Serialize the same retained binding with apply, inspection and retirement.
        Missing or unsafe guarantees must fail before any provider mutation.
        """
        ...

    async def receive(self, request: NetworkChangeRequest) -> NetworkChangeReply:
        """Apply once; report rejection only for a proven pre-mutation refusal."""
        ...

    async def inspect_sandbox_network_change(
        self, request: NetworkChangeRequest
    ) -> NetworkChangeReply:
        """Inspect once without binding anew, applying, rebasing or extending expiry."""
        ...


class LaunchNetworkChangeReceiver:
    """Called only by trusted runner dispatch, with its authenticated launch scope."""

    def __init__(
        self,
        owner: NetworkChangeLaunchOwner,
        *,
        clock: Callable[[], datetime] = _now,
        clock_guarantee: TrustedClockGuarantee | None = None,
    ) -> None:
        self._owner, self._clock = owner, clock
        self._clock_guarantee = clock_guarantee

    async def receive(
        self, authenticated_launch: RunnerNetworkTarget, request: NetworkChangeRequest
    ) -> NetworkChangeReply:
        if request.version != 2:
            return _reply(request, "unsupported")
        if request.action not in ("apply", "inspect"):
            return _reply(request, "rejected")
        now = _clock_sample(self._clock, self._clock_guarantee)
        if (
            authenticated_launch != self._owner.target
            or request.intent.key != authenticated_launch.key
            or request.intent.destination != authenticated_launch.destination
        ):
            return _reply(request, "rejected")
        if now is None and request.intent.expires_at is not None:
            return _reply(request, "clock_bound_unavailable")
        if now is not None and _expired(request, now, self._clock_guarantee):
            return _reply(request, "rejected")
        if now is None and request.action == "inspect":
            return _reply(request, "unconfirmed")
        not_before = now
        try:
            if not callable(getattr(self._owner, "timing_for", None)):
                return _reply(request, "rejected")
            timing = self._owner.timing_for(request)
            if not isinstance(timing, TrustedLaunchTiming):
                return _reply(request, "rejected")
            if now is None:
                valid, expiry = (
                    (
                        timing.intent == request.intent
                        and timing.expiry_earliest_ns is None
                        and timing.expiry_latest_ns is None
                    ),
                    None,
                )
            else:
                valid, expiry = _launch_expiry(request, timing, self._clock_guarantee, now)
            if not valid:
                return _reply(request, "rejected")
        except NotImplementedError:
            return _reply(request, "unsupported")
        except (ValueError, TypeError, AttributeError, OverflowError):
            return _reply(request, "rejected")
        try:
            if request.action == "inspect":
                if not callable(getattr(self._owner, "inspect_sandbox_network_change", None)):
                    return _reply(request, "unsupported")
                reply = await self._owner.inspect_sandbox_network_change(request)
            elif request.action == "apply":
                reply = await self._owner.receive(request)
            else:
                return _reply(request, "rejected")
        except NotImplementedError:
            return _reply(request, "unsupported" if request.action == "inspect" else "unconfirmed")
        except (TimeoutError, ConnectionError, ValueError, TypeError):
            return _reply(request, "unconfirmed")
        if not_before is None:
            return _reply(request, "unconfirmed")
        after = _clock_sample(self._clock, self._clock_guarantee)
        if after is None or not isinstance(reply, NetworkChangeReply):
            return _reply(request, "unconfirmed")
        checked = _checked_reply(request, reply, not_before, after, self._clock_guarantee)
        if checked.outcome == "observed" and checked.evidence is not None:
            accepted = checked.evidence.accepted.expires_at
            if (None if accepted is None else _utc_us(accepted)) != expiry:
                return _reply(request, "unconfirmed")
        return checked
