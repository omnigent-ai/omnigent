"""Inactive two-hop delivery with an injected launch owner and no live services."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from starlette.datastructures import Headers

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.host.network_control import HttpNetworkDestination, NetworkControlLaunch
from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.rules import EgressRule
from omnigent.planes.api import PLANE_TOKEN_HEADER
from omnigent.planes.grant_decisions import HttpCapability, LaunchIdentity, NamedTcpCapability
from omnigent.planes.grant_operations import (
    MAX_REQUEST_IDS,
    GrantDestination,
    GrantKey,
    NetworkIntent,
)
from omnigent.planes.handlers import SharedTokenAuth
from omnigent.planes.network_changes import (
    NETWORK_CHANGE_BYTES,
    NETWORK_CHANGE_CAPABILITY,
    NETWORK_CHANGE_PATH,
    AuthenticatedProjectService,
    HttpNetworkChanges,
    LaunchNetworkChangeReceiver,
    NetworkChangeEvidence,
    NetworkChangeReply,
    NetworkChangeRequest,
    RunnerNetworkTarget,
    SessionNetworkChangeReceiver,
    confirms_network_change,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry

TOKEN = "test-service-token"
HEADERS = Headers({PLANE_TOKEN_HEADER: TOKEN})


class FixtureLaunchOwner:
    """Model only the owner contract; provider/clock adaptation belongs elsewhere."""

    def __init__(self, target, clock):
        self.target, self.clock = target, clock
        self.commands = {}
        self.accepted = None
        self.applications = 0
        self.inspections = 0
        self.version = 0
        self.supported = True
        self.provider_limit = clock.now + timedelta(seconds=60)
        self.remaining = "grant"
        self.stopped = True
        self.lock = asyncio.Lock()
        self.applied = asyncio.Event()

    async def receive(self, request):
        assert request.action == "apply"
        intent = request.intent
        async with self.lock:
            if not self.supported:
                return NetworkChangeReply(request=request, outcome="unsupported")
            saved = self.commands.get(intent.operation_id)
            if saved is not None and saved != intent:
                return NetworkChangeReply(request=request, outcome="rejected")
            if saved is None:
                approvals = sum(item.expires_at is not None for item in self.commands.values())
                if (
                    intent.expected_version != self.version
                    or (self.accepted is not None and self.accepted.expires_at is None)
                    or (intent.expires_at is not None and approvals >= MAX_REQUEST_IDS)
                ):
                    return NetworkChangeReply(request=request, outcome="rejected")
                deadline = (
                    min(intent.expires_at, self.provider_limit) if intent.expires_at else None
                )
                if deadline is not None and deadline <= self.clock.now:
                    return NetworkChangeReply(request=request, outcome="rejected")
                self.commands[intent.operation_id] = intent
                self.accepted = replace(intent, expires_at=deadline)
                self.version += 1
                self.applications += 1
                self.applied.set()
            return self._observe(request)

    async def inspect_sandbox_network_change(self, request):
        assert request.action == "inspect"
        async with self.lock:
            if not self.supported:
                return NetworkChangeReply(request=request, outcome="unsupported")
            saved = self.commands.get(request.intent.operation_id)
            if saved is not None and saved != request.intent:
                return NetworkChangeReply(request=request, outcome="rejected")
            self.inspections += 1
            return self._observe(request)

    def _observe(self, request):
        if self.accepted is None or self.accepted.operation_id != request.intent.operation_id:
            return NetworkChangeReply(request=request, outcome="unconfirmed")
        deadline = self.accepted.expires_at
        return NetworkChangeReply(
            request=request,
            outcome="observed",
            evidence=NetworkChangeEvidence(
                accepted=self.accepted,
                resulting_version=self.version,
                observed_at=self.clock.now,
                remaining_access=self.remaining if deadline else "none",
                effective_expires_at=deadline,
                affected_traffic_stopped=self.stopped,
            ),
        )


class FixtureSocket:
    async def send_text(self, data):
        pass

    async def receive_text(self):
        return await asyncio.Future()

    async def close(self, **kwargs):
        pass


class FixturePod:
    """Explicit in-memory service/tunnel wiring, with one frame consumer per call."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.registry = TunnelRegistry()
        self.lookups = []
        self.service_calls = []
        self.connection = self.register()
        self.receiver = SessionNetworkChangeReceiver(
            SharedTokenAuth(TOKEN), self.registry, self.lookup, clock=lambda: scenario.clock.now
        )

    def register(self, *, capabilities=(NETWORK_CHANGE_CAPABILITY,), workspace=7, owner="owner"):
        return self.registry.register(
            "runner",
            FixtureSocket(),
            HelloFrame("0.1.0", 1, capabilities=list(capabilities)),
            owner=owner,
            workspace_id=workspace,
        )

    def lookup(self, intent):
        self.lookups.append(intent)
        return self.scenario.target

    async def service(self, request):
        self.service_calls.append(request)
        assert request.url.path == NETWORK_CHANGE_PATH
        assert request.headers[OMNIGENT_SLICE_KEY_HEADER] == "host"
        reply = await self.receiver.receive(
            self.scenario.context, Headers(request.headers), request.content
        )
        return httpx.Response(200, content=reply.model_dump_json())

    async def pump(self, *, fault=None):
        connection = self.registry.get("runner")
        while True:
            outbound = await connection.outbound_queue.get()
            frame = decode_frame(outbound.data)
            if isinstance(frame, RequestFrame):
                break
        assert frame.path == NETWORK_CHANGE_PATH
        assert frame.method == "POST"
        command = NetworkChangeRequest.model_validate_json(frame.body)
        reply = await self.scenario.launch.receive(self.scenario.target, command)
        if fault == "lost":
            self.registry.deregister("runner", session=connection)
            return
        if fault == "held":
            await asyncio.Future()
        if fault == "late":
            self.scenario.clock.now += timedelta(seconds=90)
        for response in (
            ResponseHeadFrame(frame.id, 200),
            ResponseBodyFrame(frame.id, reply.model_dump_json()),
            ResponseEndFrame(frame.id),
        ):
            self.registry.route_response_frame("runner", response, session=connection)

    async def deliver(self, request, *, fault=None):
        pump = asyncio.create_task(self.pump(fault=fault))
        try:
            async with HttpNetworkChanges(
                token=TOKEN,
                transport=httpx.MockTransport(self.service),
                clock=lambda: self.scenario.clock.now,
            ) as client:
                result = await client.send(request)
            await pump
            return result
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)


@pytest.fixture(params=["http", "tcp"])
def scenario(request):
    clock = SimpleNamespace(now=datetime(2026, 1, 1, tzinfo=UTC))
    route = TcpEgressRoute("database", "data.example.test", 5432, ("192.0.2.0/24",))
    http = HttpNetworkDestination("api.example.test", 443)
    capability = (
        HttpCapability((EgressRule(frozenset({"GET"}), http.host, "/status", http.port),))
        if request.param == "http"
        else NamedTcpCapability(route)
    )
    target = RunnerNetworkTarget(
        GrantKey(7, "project", "grant"),
        GrantDestination(
            LaunchIdentity("launch", "generation"),
            NetworkControlLaunch("host", "session", "runner"),
            http if request.param == "http" else route,
            capability,
        ),
        "owner",
    )
    intent = NetworkIntent(
        target.key,
        "operation",
        "request",
        target.destination,
        0,
        clock.now + timedelta(seconds=30),
    )
    owner = FixtureLaunchOwner(target, clock)
    return SimpleNamespace(
        clock=clock,
        target=target,
        context=AuthenticatedProjectService(7, "project"),
        owner=owner,
        launch=LaunchNetworkChangeReceiver(owner, clock=lambda: clock.now),
        request=NetworkChangeRequest(attempt_id="attempt", action="apply", intent=intent),
    )


def confirmed(scenario, reply, request=None):
    request = request or scenario.request
    return confirms_network_change(
        request.intent,
        request,
        reply,
        not_before=datetime(2026, 1, 1, tzinfo=UTC),
        now=scenario.clock.now,
    )


def test_bounded_immutable_wire_round_trip(scenario):
    wire = scenario.request.model_dump_json()
    assert NetworkChangeRequest.model_validate_json(wire) == scenario.request
    assert "monotonic" not in wire and "TrustedHostBinding" not in wire
    with pytest.raises(ValidationError):
        scenario.request.action = "inspect"
    for field, value in (("version", 2), ("binding", {}), ("attempt_id", "x" * 257)):
        body = json.loads(wire)
        body[field] = value
        with pytest.raises(ValidationError):
            NetworkChangeRequest.model_validate_json(json.dumps(body))
    body = json.loads(wire)
    body["intent"]["destination"]["host_launch"]["workspace_id"] = 9
    with pytest.raises(ValidationError):
        NetworkChangeRequest.model_validate_json(json.dumps(body))


@pytest.mark.parametrize("fault", ["workspace", "conditional", "utc", "identifier", "rules"])
def test_invalid_intent_is_refused_before_delivery(scenario, fault):
    body = json.loads(scenario.request.model_dump_json())
    intent = body["intent"]
    if fault == "workspace":
        intent["key"]["workspace_id"] = True
    elif fault == "conditional":
        intent["expected_version"] = 2**63 - 1
    elif fault == "utc":
        intent["expires_at"] = "2026-01-01T00:00:30"
    elif fault == "identifier":
        intent["operation_id"] = ""
    else:
        capability = intent["destination"]["capability"]
        if "rules" in capability:
            capability["rules"] *= 17
        else:
            capability["route"]["allowed_cidrs"] *= 17
    with pytest.raises(ValidationError):
        NetworkChangeRequest.model_validate_json(json.dumps(body))


async def test_accepted_delivery_and_two_pods_apply_once(scenario):
    first, second = FixturePod(scenario), FixturePod(scenario)
    duplicate = scenario.request.model_copy(update={"attempt_id": "other-pod"})
    replies = await asyncio.gather(first.deliver(scenario.request), second.deliver(duplicate))
    assert all(
        confirmed(scenario, reply, command)
        for reply, command in zip(replies, (scenario.request, duplicate), strict=True)
    )
    assert scenario.owner.applications == 1
    assert len(scenario.owner.commands) == 1
    assert len(first.lookups) == len(second.lookups) == 1
    assert len(first.service_calls) == len(second.service_calls) == 1


async def test_authentication_and_scope_precede_parsing_or_lookup(scenario):
    pod = FixturePod(scenario)
    with pytest.raises(PermissionError, match="Service authentication required"):
        await pod.receiver.receive(scenario.context, Headers(), b"invalid JSON")
    with pytest.raises(ValueError, match="too large"):
        await pod.receiver.receive(scenario.context, HEADERS, b" " * (NETWORK_CHANGE_BYTES + 1))
    for context in (
        AuthenticatedProjectService(9, "project"),
        AuthenticatedProjectService(7, "other"),
    ):
        reply = await pod.receiver.receive(
            context, HEADERS, scenario.request.model_dump_json().encode()
        )
        assert reply.outcome == "rejected"
    assert pod.lookups == [] and pod.connection.outbound_queue.empty()


@pytest.mark.parametrize(
    "field",
    [
        "host",
        "session",
        "runner",
        "launch",
        "generation",
        "grant",
        "capability",
    ],
)
async def test_entire_trusted_target_must_match(scenario, field):
    intent = scenario.request.intent
    destination = intent.destination
    if field in ("host", "session", "runner"):
        destination = replace(
            destination, host_launch=replace(destination.host_launch, **{f"{field}_id": "foreign"})
        )
    elif field in ("launch", "generation"):
        destination = replace(
            destination,
            launch=replace(
                destination.launch, **{"launch_id" if field == "launch" else field: "foreign"}
            ),
        )
    elif field == "capability":
        capability = destination.capability
        if isinstance(capability, HttpCapability):
            destination = replace(
                destination,
                capability=HttpCapability((replace(capability.rules[0], path_pattern="/other"),)),
            )
        else:
            route = replace(capability.route, name="other-route")
            destination = replace(
                destination, destination=route, capability=NamedTcpCapability(route)
            )
    intent = replace(
        intent,
        destination=destination,
        key=replace(intent.key, grant_id="foreign") if field == "grant" else intent.key,
    )
    command = NetworkChangeRequest(attempt_id="wrong-target", action="apply", intent=intent)
    pod = FixturePod(scenario)
    reply = await pod.receiver.receive(
        scenario.context, HEADERS, command.model_dump_json().encode()
    )
    local = await scenario.launch.receive(scenario.target, command)
    assert reply.outcome == local.outcome == "rejected"
    assert len(pod.lookups) == 1 and pod.connection.outbound_queue.empty()
    assert scenario.owner.applications == 0


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("absent", "no_tunnel"),
        ("capability", "unsupported"),
        ("workspace", "rejected"),
        ("owner", "rejected"),
        ("replacement", "unconfirmed"),
    ],
)
async def test_missing_or_replaced_tunnel_never_forwards(scenario, monkeypatch, fault, expected):
    pod = FixturePod(scenario)
    if fault == "absent":
        pod.registry.deregister("runner", session=pod.connection)
    elif fault == "replacement":
        original = pod.registry.open_request

        def replace_before_send(*args, **kwargs):
            pod.register()
            return original(*args, **kwargs)

        monkeypatch.setattr(pod.registry, "open_request", replace_before_send)
    else:
        pod.connection = pod.register(
            capabilities=() if fault == "capability" else (NETWORK_CHANGE_CAPABILITY,),
            workspace=9 if fault == "workspace" else 7,
            owner="foreign" if fault == "owner" else "owner",
        )
    reply = await pod.receiver.receive(
        scenario.context, HEADERS, scenario.request.model_dump_json().encode()
    )
    assert reply.outcome == expected and not confirmed(scenario, reply)
    connection = pod.registry.get("runner")
    assert connection is None or connection.outbound_queue.empty()
    assert len(pod.lookups) == 1 and scenario.owner.applications == 0


async def test_lost_reply_allows_one_explicit_inspection_without_resend(scenario):
    lost = await FixturePod(scenario).deliver(scenario.request, fault="lost")
    assert lost.outcome == "unconfirmed" and not confirmed(scenario, lost)
    scenario.clock.now += timedelta(seconds=5)
    inspection = scenario.request.model_copy(update={"action": "inspect", "attempt_id": "inspect"})
    reply = await FixturePod(scenario).deliver(inspection)
    assert confirmed(scenario, reply, inspection)
    assert scenario.owner.applications == scenario.owner.inspections == 1
    assert reply.evidence.accepted.expires_at == scenario.request.intent.expires_at


@pytest.mark.parametrize("delivered", [False, True], ids=["not-applied", "applied"])
async def test_inspection_retry_never_enters_apply(scenario, monkeypatch, delivered):
    if delivered:
        await scenario.launch.receive(scenario.target, scenario.request)
    before = (scenario.owner.applications, dict(scenario.owner.commands), scenario.owner.accepted)

    async def forbidden_apply(request):
        pytest.fail("Inspection entered the mutating callback")

    monkeypatch.setattr(scenario.owner, "receive", forbidden_apply)
    inspection = scenario.request.model_copy(update={"action": "inspect", "attempt_id": "retry"})
    reply = await FixturePod(scenario).deliver(inspection)
    assert reply.outcome == ("observed" if delivered else "unconfirmed")
    assert scenario.owner.inspections == 1
    assert (
        scenario.owner.applications,
        scenario.owner.commands,
        scenario.owner.accepted,
    ) == before


@pytest.mark.parametrize("support", ["absent", "unimplemented"])
async def test_older_owner_inspection_never_falls_back_to_apply(scenario, support):
    async def forbidden_apply(request):
        pytest.fail("Old owner inspection fell back to apply")

    owner = SimpleNamespace(target=scenario.target, receive=forbidden_apply)
    if support == "unimplemented":

        async def unsupported_inspection(request):
            raise NotImplementedError

        owner.inspect_sandbox_network_change = unsupported_inspection
    scenario.launch = LaunchNetworkChangeReceiver(owner, clock=lambda: scenario.clock.now)
    inspection = scenario.request.model_copy(update={"action": "inspect", "attempt_id": "retry"})
    pod = FixturePod(scenario)
    reply = await pod.deliver(inspection)
    assert reply.outcome == "unsupported" and not confirmed(scenario, reply, inspection)
    assert len(pod.service_calls) == len(pod.lookups) == 1
    assert scenario.owner.applications == 0


async def test_cancellation_after_application_never_acknowledges_or_retries(scenario):
    pod = FixturePod(scenario)
    delivery = asyncio.create_task(pod.deliver(scenario.request, fault="held"))
    await asyncio.wait_for(scenario.owner.applied.wait(), 1)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    assert scenario.owner.applications == 1 and not pod.connection.in_flight
    inspection = scenario.request.model_copy(update={"action": "inspect", "attempt_id": "inspect"})
    assert confirmed(scenario, await FixturePod(scenario).deliver(inspection), inspection)
    assert scenario.owner.applications == 1


@pytest.mark.parametrize(
    "fault",
    [
        401,
        403,
        422,
        404,
        501,
        "unimplemented",
        "lost",
        "malformed",
        "oversize",
    ],
)
async def test_old_or_ambiguous_service_is_single_attempt(scenario, fault):
    calls = []

    def service(request):
        calls.append(request)
        if fault == "unimplemented":
            raise NotImplementedError
        if fault == "lost":
            raise httpx.ReadTimeout("Lost response")
        if fault == "malformed":
            return httpx.Response(200, json={"outcome": "observed"})
        if fault == "oversize":
            return httpx.Response(200, content=b" " * (NETWORK_CHANGE_BYTES + 1))
        return httpx.Response(fault)

    async with HttpNetworkChanges(
        token=TOKEN, transport=httpx.MockTransport(service), clock=lambda: scenario.clock.now
    ) as client:
        reply = await client.send(scenario.request)
    expected = "unsupported" if fault in (404, 501, "unimplemented") else "unconfirmed"
    if fault in (401, 403, 422):
        expected = "rejected"
    assert reply.outcome == expected
    assert not confirmed(scenario, reply)
    assert len(calls) == 1 and scenario.owner.applications == 0


async def test_provider_support_conflicts_and_shortened_deadline(scenario):
    pod = FixturePod(scenario)
    scenario.owner.supported = False
    assert (await pod.deliver(scenario.request)).outcome == "unsupported"
    assert scenario.owner.applications == 0
    scenario.owner.supported = True
    scenario.owner.provider_limit = scenario.clock.now + timedelta(seconds=10)
    narrowed = await pod.deliver(scenario.request)
    assert narrowed.outcome == "observed" and not confirmed(scenario, narrowed)
    accepted_deadline = narrowed.evidence.accepted.expires_at
    assert (
        accepted_deadline
        < narrowed.request.intent.expires_at
        == scenario.request.intent.expires_at
    )
    scenario.clock.now += timedelta(seconds=1)
    scenario.owner.provider_limit += timedelta(seconds=30)
    duplicate = await pod.deliver(scenario.request.model_copy(update={"attempt_id": "duplicate"}))
    assert duplicate.evidence.accepted.expires_at == accepted_deadline
    conflicting = NetworkChangeRequest(
        attempt_id="conflict",
        action="apply",
        intent=replace(
            scenario.request.intent,
            expires_at=scenario.request.intent.expires_at + timedelta(seconds=1),
        ),
    )
    assert (await pod.deliver(conflicting)).outcome == "rejected"
    assert scenario.owner.applications == 1


async def test_passed_and_late_deadlines_never_confirm(scenario):
    pod = FixturePod(scenario)
    scenario.owner.provider_limit = scenario.clock.now
    assert (await pod.deliver(scenario.request)).outcome == "rejected"
    assert scenario.owner.applications == 0
    scenario.owner.provider_limit += timedelta(seconds=60)
    late = await pod.deliver(scenario.request, fault="late")
    assert late.outcome == "unconfirmed" and scenario.owner.applications == 1
    before = len(pod.service_calls)
    async with HttpNetworkChanges(
        token=TOKEN, transport=httpx.MockTransport(pod.service), clock=lambda: scenario.clock.now
    ) as client:
        assert (await client.send(scenario.request)).outcome == "rejected"
    assert len(pod.service_calls) == before


@pytest.mark.parametrize(
    "fault",
    [
        "stale",
        "future",
        "unknown",
        "version",
        "echo",
        "target",
        "missing_deadline",
        "unattested_clip",
    ],
)
async def test_stale_or_mismatched_evidence_cannot_confirm(scenario, fault):
    reply = await scenario.launch.receive(scenario.target, scenario.request)
    evidence = reply.evidence
    if fault in ("stale", "future"):
        evidence = evidence.model_copy(
            update={
                "observed_at": scenario.clock.now
                + timedelta(seconds=-1 if fault == "stale" else 1)
            }
        )
    elif fault == "unknown":
        evidence = evidence.model_copy(update={"remaining_access": "unknown"})
    elif fault == "version":
        evidence = evidence.model_copy(update={"resulting_version": 2})
    elif fault == "target":
        evidence = evidence.model_copy(
            update={
                "accepted": replace(
                    evidence.accepted,
                    destination=replace(
                        evidence.accepted.destination,
                        launch=LaunchIdentity("foreign", "generation"),
                    ),
                )
            }
        )
    elif fault == "missing_deadline":
        evidence = evidence.model_copy(
            update={
                "accepted": replace(evidence.accepted, expires_at=None),
            }
        )
    elif fault == "unattested_clip":
        evidence = evidence.model_copy(
            update={
                "effective_expires_at": evidence.accepted.expires_at - timedelta(seconds=1),
            }
        )
    reply = reply.model_copy(update={"evidence": evidence})
    if fault == "echo":
        reply = reply.model_copy(
            update={"request": scenario.request.model_copy(update={"attempt_id": "old-attempt"})}
        )
    assert not confirmed(scenario, reply)

    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=reply.model_dump_json())
        ),
        clock=lambda: scenario.clock.now,
    ) as client:
        assert (await client.send(scenario.request)).outcome == "unconfirmed"


@pytest.mark.parametrize("newer", ["attempt", "pending_operation"])
async def test_late_proof_cannot_confirm_newer_attempt_or_intent(scenario, newer):
    old = await FixturePod(scenario).deliver(scenario.request)
    assert confirmed(scenario, old)
    intent = scenario.request.intent
    if newer == "pending_operation":
        intent = replace(intent, operation_id="recovery", expected_version=1, expires_at=None)
    current = NetworkChangeRequest(attempt_id="new-attempt", action="apply", intent=intent)
    assert not confirms_network_change(
        intent, current, old, not_before=scenario.clock.now, now=scenario.clock.now
    )

    calls = []

    def late_response(request):
        calls.append(request)
        return httpx.Response(200, content=old.model_dump_json())

    async with HttpNetworkChanges(
        token=TOKEN, transport=httpx.MockTransport(late_response), clock=lambda: scenario.clock.now
    ) as client:
        assert (await client.send(current)).outcome == "unconfirmed"
    assert len(calls) == scenario.owner.applications == 1


async def test_only_trusted_dispatch_launch_can_select_owner(scenario):
    foreign = replace(scenario.target, owner_id="foreign")
    reply = await scenario.launch.receive(foreign, scenario.request)
    assert reply.outcome == "rejected" and scenario.owner.applications == 0


async def test_history_is_bounded_and_revocation_fences_replays(scenario):
    owner = scenario.owner
    original = scenario.request
    for index in range(MAX_REQUEST_IDS):
        command = NetworkChangeRequest(
            attempt_id=f"attempt-{index}",
            action="apply",
            intent=replace(
                original.intent,
                operation_id=f"operation-{index}",
                request_id=f"request-{index}",
                expected_version=index,
            ),
        )
        assert (await scenario.launch.receive(scenario.target, command)).outcome == "observed"
    full = NetworkChangeRequest(
        attempt_id="full",
        action="apply",
        intent=replace(original.intent, operation_id="overflow", expected_version=MAX_REQUEST_IDS),
    )
    assert (await scenario.launch.receive(scenario.target, full)).outcome == "rejected"
    revoke = NetworkChangeRequest(
        attempt_id="revoke",
        action="apply",
        intent=replace(full.intent, operation_id="revoke", expires_at=None),
    )
    owner.stopped = False
    uncertain = await scenario.launch.receive(scenario.target, revoke)
    assert uncertain.outcome == "unconfirmed" and not confirmed(scenario, uncertain, revoke)
    owner.stopped = True
    inspection = revoke.model_copy(update={"action": "inspect", "attempt_id": "inspect-revoke"})
    assert confirmed(
        scenario, await scenario.launch.receive(scenario.target, inspection), inspection
    )
    assert len(owner.commands) == owner.applications == MAX_REQUEST_IDS + 1
    assert (await scenario.launch.receive(scenario.target, original)).outcome == "rejected"


async def test_uninvoked_receivers_have_no_work(scenario):
    pod = FixturePod(scenario)
    assert pod.service_calls == pod.lookups == []
    assert scenario.owner.commands == {} and scenario.owner.applications == 0
    assert pod.connection.outbound_queue.empty() and not pod.connection.in_flight
