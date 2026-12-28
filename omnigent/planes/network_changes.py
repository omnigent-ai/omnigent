"""Dormant network-change transport; no registration, storage or runtime caller."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.datastructures import Headers

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.host.network_control import HttpNetworkDestination
from omnigent.inner.egress.grants import _destination
from omnigent.planes.grant_decisions import HttpCapability
from omnigent.planes.grant_operations import GrantDestination, GrantKey, NetworkIntent
from omnigent.planes.handlers import PlaneAuth
from omnigent.planes.http_client import _HttpPlaneClient
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runner.transports.ws_tunnel.transport import CANCEL_ON_ABANDON, WSTunnelTransport

NETWORK_CHANGE_PATH = "/internal/v1/sandbox-network-changes"
NETWORK_CHANGE_CAPABILITY = "sandbox_network_change_v1"
NETWORK_CHANGE_BYTES = 128 * 1024
NETWORK_CHANGE_TIMEOUT = 5.0


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("UTC required")
    return value


def _bounded_intent(intent: NetworkIntent) -> NetworkIntent:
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


class _WireValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class NetworkChangeRequest(_WireValue):
    version: Literal[1] = 1
    attempt_id: str = Field(min_length=1, max_length=256)
    action: Literal["apply", "inspect"]
    intent: NetworkIntent

    _validate_intent = field_validator("intent")(_bounded_intent)


class NetworkChangeEvidence(_WireValue):
    """Launch-owner-validated evidence; all wire times are conservative UTC."""

    accepted: NetworkIntent
    resulting_version: int = Field(ge=1, le=2**63 - 1)
    observed_at: datetime
    remaining_access: Literal["none", "grant", "independent", "unknown"]
    effective_expires_at: datetime | None
    affected_traffic_stopped: bool

    _validate_intent = field_validator("accepted")(_bounded_intent)
    _validate_observed_at = field_validator("observed_at")(_utc)

    @field_validator("effective_expires_at")
    @classmethod
    def utc_expiry(cls, value: datetime | None) -> datetime | None:
        return _utc(value) if value is not None else None


class NetworkChangeReply(_WireValue):
    version: Literal[1] = 1
    request: NetworkChangeRequest
    outcome: Literal["observed", "unsupported", "rejected", "no_tunnel", "unconfirmed"]
    evidence: NetworkChangeEvidence | None = None


def _checked_reply(
    request: NetworkChangeRequest,
    reply: NetworkChangeReply,
    not_before: datetime,
    now: datetime,
) -> NetworkChangeReply:
    if reply.request != request:
        return _reply(request, "unconfirmed")
    evidence = reply.evidence
    if reply.outcome != "observed":
        return reply if evidence is None else _reply(request, "unconfirmed")
    if (
        evidence is None
        or replace(request.intent, expires_at=evidence.accepted.expires_at) != evidence.accepted
        or evidence.resulting_version != request.intent.expected_version + 1
        or not _utc(not_before) <= evidence.observed_at <= _utc(now)
    ):
        return _reply(request, "unconfirmed")
    deadline = request.intent.expires_at
    accepted = evidence.accepted.expires_at
    if deadline is not None:
        valid = (
            accepted is not None
            and now < accepted <= deadline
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
    current: NetworkIntent,
    request: NetworkChangeRequest,
    reply: NetworkChangeReply,
    *,
    not_before: datetime,
    now: datetime,
) -> bool:
    """Check exact fresh evidence; the project must separately recheck authority."""
    evidence = reply.evidence
    return (
        request.intent == current
        and evidence is not None
        and evidence.accepted == current
        and _checked_reply(request, reply, not_before, now).outcome == "observed"
    )


def _reply(request: NetworkChangeRequest, outcome: str) -> NetworkChangeReply:
    return NetworkChangeReply.model_validate({"request": request, "outcome": outcome})


def _expired(request: NetworkChangeRequest, now: datetime) -> bool:
    deadline = request.intent.expires_at
    return deadline is not None and _utc(now) >= deadline


async def _send_once(
    client: httpx.AsyncClient,
    request: NetworkChangeRequest,
    *,
    headers: dict[str, str] | None = None,
    extensions: dict[str, object] | None = None,
    clock: Callable[[], datetime] = _now,
) -> NetworkChangeReply:
    not_before = clock()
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
                reply = NetworkChangeReply.model_validate_json(received)
                return _checked_reply(request, reply, not_before, clock())
    except NotImplementedError:
        return _reply(request, "unsupported")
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
    ) -> None:
        super().__init__(token=token, base_url=base_url, transport=transport)
        self._wall_clock = clock

    async def send(self, request: NetworkChangeRequest) -> NetworkChangeReply:
        if _expired(request, self._wall_clock()):
            return _reply(request, "rejected")
        reply = await _send_once(
            self._client,
            request,
            headers={OMNIGENT_SLICE_KEY_HEADER: request.intent.destination.host_launch.host_id},
            clock=self._wall_clock,
        )
        return _reply(request, "unconfirmed") if _expired(request, self._wall_clock()) else reply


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
        lookup: Callable[[NetworkIntent], RunnerNetworkTarget | None],
        *,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._auth, self._registry, self._lookup, self._clock = auth, registry, lookup, clock

    async def receive(
        self, context: AuthenticatedProjectService, headers: Headers, body: bytes
    ) -> NetworkChangeReply:
        if not self._auth.authenticate(headers):
            raise PermissionError("Service authentication required")
        if len(body) > NETWORK_CHANGE_BYTES:
            raise ValueError("Network change too large")
        request = NetworkChangeRequest.model_validate_json(body)
        intent = request.intent
        if (
            context.workspace_id != intent.key.workspace_id
            or context.project_id != intent.key.project_id
            or _expired(request, self._clock())
        ):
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
            or connection.workspace_id != context.workspace_id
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
            )
        if self._registry.get(connection.runner_id) is not connection or _expired(
            request, self._clock()
        ):
            return _reply(request, "unconfirmed")
        return reply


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
    """

    target: RunnerNetworkTarget

    async def receive(self, request: NetworkChangeRequest) -> NetworkChangeReply:
        """Apply once; called only for an explicit apply request."""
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
    ) -> None:
        self._owner, self._clock = owner, clock

    async def receive(
        self, authenticated_launch: RunnerNetworkTarget, request: NetworkChangeRequest
    ) -> NetworkChangeReply:
        if (
            authenticated_launch != self._owner.target
            or request.intent.key != authenticated_launch.key
            or request.intent.destination != authenticated_launch.destination
            or _expired(request, self._clock())
        ):
            return _reply(request, "rejected")
        not_before = self._clock()
        try:
            if request.action == "inspect":
                if not callable(getattr(self._owner, "inspect_sandbox_network_change", None)):
                    return _reply(request, "unsupported")
                reply = await self._owner.inspect_sandbox_network_change(request)
            else:
                reply = await self._owner.receive(request)
        except NotImplementedError:
            return _reply(request, "unsupported")
        except (TimeoutError, ConnectionError):
            return _reply(request, "unconfirmed")
        return _checked_reply(request, reply, not_before, self._clock())
