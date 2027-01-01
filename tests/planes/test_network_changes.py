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

import omnigent.planes.network_changes as network_changes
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
    TrustedClockGuarantee,
    TrustedLaunchTiming,
    UnsupportedNetworkChangeVersion,
    confirms_network_change,
    utc_microsecond_interval,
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
_UNSPECIFIED_SCOPE = object()
WIRE_INTENT_FIELDS = {
    "key",
    "operation_id",
    "request_id",
    "destination",
    "expected_version",
    "expires_at",
}


@pytest.fixture
def frozen_v2_exchange(scenario, action):
    """Literal peer examples, independent of model schemas and serialization."""
    if scenario.protocol == "http":
        destination = {"host": "api.example.test", "port": 443}
        capability = {
            "rules": [
                {
                    "methods": ["GET"],
                    "host_pattern": "api.example.test",
                    "path_pattern": "/status",
                    "port": 443,
                    "protocol": "http",
                    "grpc_service_pattern": None,
                    "grpc_method_pattern": None,
                }
            ],
        }
    else:
        destination = {
            "name": "database",
            "host": "data.example.test",
            "port": 5432,
            "allowed_cidrs": ["192.0.2.0/24"],
        }
        capability = {"route": destination}
    intent = {
        "key": {"workspace_id": 7, "project_id": "project", "grant_id": "grant"},
        "operation_id": "operation",
        "request_id": "request",
        "destination": {
            "launch": {"launch_id": "launch", "generation": "generation"},
            "host_launch": {"host_id": "host", "session_id": "session", "runner_id": "runner"},
            "destination": destination,
            "capability": capability,
        },
        "expected_version": 9,
        "expires_at": "2026-01-01T00:00:30Z",
    }
    request = {"version": 2, "attempt_id": f"mapped-{action}", "action": action, "intent": intent}
    reply = {
        "version": 2,
        "request": request,
        "outcome": "observed",
        "evidence": {
            "accepted": intent,
            "resulting_version": 10,
            "observed_earliest": 1767225600000000,
            "observed_latest": 1767225600000000,
            "remaining_access": "grant",
            "effective_expires_at": "2026-01-01T00:00:30Z",
            "affected_traffic_stopped": True,
        },
    }
    return request, reply


def utc_us(value):
    return (value - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)


def clock_guarantee(clock, error_us=0):
    instant = utc_us(clock.now)
    return TrustedClockGuarantee(error_us, instant - 120_000_000, instant + 120_000_000)


def configure_clocks(scenario, *, host_us, project_us):
    scenario.clock.host_guarantee = clock_guarantee(scenario.clock, host_us)
    scenario.clock.project_guarantee = clock_guarantee(scenario.clock, project_us)
    scenario.launch = LaunchNetworkChangeReceiver(
        scenario.owner,
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.host_guarantee,
    )


class FixtureLaunchOwner:
    """Model only the owner contract; provider/clock adaptation belongs elsewhere."""

    def __init__(self, target, clock):
        self.target, self.clock = target, clock
        self.commands = {}
        self.expiry_intervals = {}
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

    def timing_for(self, request):
        interval = self.expiry_intervals.get(request.intent.operation_id)
        if interval is None:
            if request.intent.expires_at is None:
                interval = (None, None)
            else:
                latest = min(utc_us(request.intent.expires_at), utc_us(self.provider_limit))
                interval = (
                    (latest - 2 * self.clock.host_guarantee.error_us) * 1000,
                    latest * 1000,
                )
        return TrustedLaunchTiming(request.intent, self.clock.project_guarantee, *interval)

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
                timing = self.timing_for(request)
                deadline = (
                    None
                    if timing.expiry_earliest_ns is None
                    else (
                        datetime(1970, 1, 1, tzinfo=UTC)
                        + timedelta(microseconds=timing.expiry_earliest_ns // 1000)
                    )
                )
                if deadline is not None and deadline <= self.clock.now:
                    return NetworkChangeReply(request=request, outcome="rejected")
                self.commands[intent.operation_id] = intent
                self.expiry_intervals[intent.operation_id] = (
                    timing.expiry_earliest_ns,
                    timing.expiry_latest_ns,
                )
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
        if self.clock.host_guarantee is None:
            return NetworkChangeReply(request=request, outcome="unconfirmed")
        if self.accepted is None or self.accepted.operation_id != request.intent.operation_id:
            return NetworkChangeReply(request=request, outcome="unconfirmed")
        deadline = self.accepted.expires_at
        observed = utc_us(self.clock.now)
        error = self.clock.host_guarantee.error_us
        earliest, latest = utc_microsecond_interval(
            (observed - error) * 1000, (observed + error) * 1000
        )
        return NetworkChangeReply(
            request=request,
            outcome="observed",
            evidence=NetworkChangeEvidence(
                accepted=self.accepted,
                resulting_version=self.version,
                observed_earliest=earliest,
                observed_latest=latest,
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
            SharedTokenAuth(TOKEN),
            self.registry,
            self.lookup,
            clock=lambda: scenario.clock.now,
            clock_guarantee=scenario.clock.project_guarantee,
        )

    def register(
        self,
        *,
        capabilities=(NETWORK_CHANGE_CAPABILITY,),
        workspace=_UNSPECIFIED_SCOPE,
        owner=_UNSPECIFIED_SCOPE,
    ):
        return self.registry.register(
            "runner",
            FixtureSocket(),
            HelloFrame("0.1.0", 1, capabilities=list(capabilities)),
            owner=self.scenario.target.owner_id if owner is _UNSPECIFIED_SCOPE else owner,
            workspace_id=self.scenario.target.key.workspace_id
            if workspace is _UNSPECIFIED_SCOPE
            else workspace,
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
                clock_guarantee=self.scenario.clock.project_guarantee,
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
    clock.project_guarantee = clock_guarantee(clock)
    clock.host_guarantee = clock_guarantee(clock)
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
        protocol=request.param,
        clock=clock,
        target=target,
        context=AuthenticatedProjectService(7, "project"),
        owner=owner,
        project_intent=intent,
        launch=LaunchNetworkChangeReceiver(
            owner, clock=lambda: clock.now, clock_guarantee=clock.host_guarantee
        ),
        request=NetworkChangeRequest(
            attempt_id="attempt",
            action="apply",
            intent=network_changes.project_intent_to_wire(intent),
        ),
    )


def confirmed(scenario, reply, request=None):
    request = request or scenario.request
    return confirms_network_change(
        request.intent,
        request,
        reply,
        not_before=datetime(2026, 1, 1, tzinfo=UTC),
        now=scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    )


@pytest.mark.parametrize("action", ["apply", "inspect"])
async def test_six_field_intents_round_trip_with_frozen_v2(scenario, frozen_v2_exchange, action):
    frozen_request, frozen_reply = frozen_v2_exchange
    project = replace(scenario.project_intent, expected_version=9, last_acknowledged_version=7)
    intent = network_changes.project_intent_to_wire(project)
    request = NetworkChangeRequest(attempt_id="mapped-apply", action="apply", intent=intent)
    scenario.owner.version = 9
    reply = await FixturePod(scenario).deliver(request)
    if action == "inspect":
        request = request.model_copy(update={"action": "inspect", "attempt_id": "mapped-inspect"})
        reply = await FixturePod(scenario).deliver(request)
    assert reply.outcome == "observed" and reply.evidence.resulting_version == 10
    assert json.loads(request.model_dump_json()) == frozen_request
    payload = json.loads(reply.model_dump_json())
    assert payload == frozen_reply
    for encoded in (payload["request"]["intent"], payload["evidence"]["accepted"]):
        assert set(encoded) == WIRE_INTENT_FIELDS
    decoded_request = NetworkChangeRequest.model_validate_json(json.dumps(frozen_request))
    decoded_reply = NetworkChangeReply.model_validate_json(json.dumps(frozen_reply))
    assert decoded_request == request
    assert decoded_reply == reply
    assert json.loads(decoded_request.model_dump_json()) == frozen_request
    assert json.loads(decoded_reply.model_dump_json()) == frozen_reply
    assert project.last_acknowledged_version == 7 and project.expected_version == 9
    with pytest.raises(ValidationError):
        NetworkChangeRequest(attempt_id="unmapped", action="apply", intent=project)


@pytest.mark.parametrize("location", ["intent", "echo", "accepted"])
async def test_seventh_intent_field_is_invalid(scenario, location):
    reply = await FixturePod(scenario).deliver(scenario.request)
    body = json.loads((scenario.request if location == "intent" else reply).model_dump_json())
    target = (
        body["intent"]
        if location == "intent"
        else (body["request"]["intent"] if location == "echo" else body["evidence"]["accepted"])
    )
    target["last_acknowledged_version"] = 7
    model = NetworkChangeRequest if location == "intent" else NetworkChangeReply
    with pytest.raises(ValidationError):
        model.model_validate_json(json.dumps(body))


async def test_bounded_deep_json_request_is_refused_without_dispatch(scenario):
    body = b'{"version":2,"padding":' + b"[" * 60000 + b"0" + b"]" * 60000 + b"}"
    assert len(body) < NETWORK_CHANGE_BYTES
    pod = FixturePod(scenario)
    with pytest.raises(ValueError, match="nesting"):
        await pod.receiver.receive(scenario.context, HEADERS, body)
    assert not pod.lookups and pod.connection.outbound_queue.empty()
    assert scenario.owner.applications == 0


async def test_bounded_deep_json_reply_stays_unconfirmed_after_application(scenario):
    applied = await FixturePod(scenario).deliver(scenario.request)
    assert applied.outcome == "observed"
    body = b'{"version":2,"padding":' + b"[" * 60000 + b"0" + b"]" * 60000 + b"}"
    assert len(body) < NETWORK_CHANGE_BYTES
    calls = []

    def malformed_reply(request):
        calls.append(request)
        return httpx.Response(200, content=body)

    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(malformed_reply),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        reply = await client.send(scenario.request)
    assert reply.outcome == "unconfirmed" and not confirmed(scenario, reply)
    assert len(calls) == scenario.owner.applications == 1


async def test_invalid_action_never_falls_back_to_apply(scenario, monkeypatch):
    async def forbidden_apply(request):
        pytest.fail("Invalid action fell back to apply")

    monkeypatch.setattr(scenario.owner, "receive", forbidden_apply)
    request = scenario.request.model_copy(update={"action": "invalid"})
    reply = await scenario.launch.receive(scenario.target, request)
    assert reply.outcome == "rejected" and scenario.owner.applications == 0


async def test_unimplemented_apply_preserves_possible_mutation(scenario, monkeypatch):
    apply = scenario.owner.receive

    async def apply_then_raise(request):
        await apply(request)
        raise NotImplementedError("Reply unavailable after application")

    monkeypatch.setattr(scenario.owner, "receive", apply_then_raise)
    pod = FixturePod(scenario)
    reply = await pod.deliver(scenario.request)
    assert scenario.owner.applications == scenario.owner.version == 1
    assert scenario.owner.accepted == scenario.request.intent
    assert reply.outcome == "unconfirmed" and reply.evidence is None
    assert not confirmed(scenario, reply)
    assert len(pod.service_calls) == len(pod.lookups) == 1


@pytest.mark.parametrize("action", ["apply", "inspect"])
@pytest.mark.parametrize(
    "fault",
    [
        "raise_unimplemented",
        "raise_version",
        "stream_unimplemented",
        "stream_version",
        "reply_version",
        "echo_version",
    ],
)
async def test_post_dispatch_protocol_failures_preserve_apply_uncertainty(scenario, action, fault):
    command = scenario.request
    if action == "inspect":
        await scenario.launch.receive(scenario.target, command)
        command = command.model_copy(update={"action": action, "attempt_id": "inspect"})
    calls = []
    failure = UnsupportedNetworkChangeVersion if fault.endswith("version") else NotImplementedError

    class InterruptedReply(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"version":2,'
            raise failure("Reply interrupted after dispatch")

    async def service(request):
        calls.append(request)
        delivered = NetworkChangeRequest.model_validate_json(request.content)
        reply = await scenario.launch.receive(scenario.target, delivered)
        assert reply.outcome == "observed" and scenario.owner.applications == 1
        if fault.startswith("raise_"):
            raise failure("Reply unavailable after dispatch")
        if fault.startswith("stream_"):
            return httpx.Response(200, stream=InterruptedReply())
        payload = json.loads(reply.model_dump_json())
        envelope = payload if fault == "reply_version" else payload["request"]
        envelope["version"] = 3
        return httpx.Response(200, json=payload)

    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(service),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        reply = await client.send(command)
    assert reply.outcome == ("unconfirmed" if action == "apply" else "unsupported")
    assert reply.request == command and reply.evidence is None
    assert not confirmed(scenario, reply, command)
    assert len(calls) == scenario.owner.applications == 1
    assert scenario.owner.inspections == (action == "inspect")


@pytest.mark.parametrize("action", ["apply", "inspect"])
@pytest.mark.parametrize("envelope", ["reply", "echo"])
async def test_in_process_unknown_reply_version_preserves_apply_uncertainty(
    scenario, monkeypatch, action, envelope
):
    command = scenario.request
    if action == "inspect":
        await scenario.launch.receive(scenario.target, command)
        command = command.model_copy(update={"action": action, "attempt_id": "inspect"})
    callback_name = "receive" if action == "apply" else "inspect_sandbox_network_change"
    callback = getattr(scenario.owner, callback_name)

    async def unknown_version(request):
        reply = await callback(request)
        if envelope == "reply":
            return reply.model_copy(update={"version": 3})
        return reply.model_copy(update={"request": request.model_copy(update={"version": 3})})

    monkeypatch.setattr(scenario.owner, callback_name, unknown_version)
    reply = await scenario.launch.receive(scenario.target, command)
    assert reply.outcome == ("unconfirmed" if action == "apply" else "unsupported")
    assert reply.evidence is None and not confirmed(scenario, reply, command)
    assert scenario.owner.applications == 1
    assert scenario.owner.inspections == (action == "inspect")


@pytest.mark.parametrize("action", ["apply", "inspect"])
async def test_preflight_nonimplementation_stays_unsupported(scenario, monkeypatch, action):
    def unsupported_timing(request):
        raise NotImplementedError("Preflight unavailable before mutation")

    monkeypatch.setattr(scenario.owner, "timing_for", unsupported_timing)
    command = scenario.request.model_copy(update={"action": action})
    reply = await FixturePod(scenario).deliver(command)
    assert reply.outcome == "unsupported" and reply.evidence is None
    assert scenario.owner.applications == scenario.owner.inspections == 0


@pytest.mark.parametrize(
    "workspace,tunnel_workspace,expected",
    [(0, None, "observed"), (7, None, "rejected"), (0, 7, "rejected")],
)
async def test_canonical_workspace_tunnel_matching(
    scenario, workspace, tunnel_workspace, expected
):
    key = replace(scenario.target.key, workspace_id=workspace)
    scenario.target = replace(scenario.target, key=key)
    scenario.owner.target = scenario.target
    scenario.context = AuthenticatedProjectService(workspace, "project")
    scenario.request = scenario.request.model_copy(
        update={"intent": replace(scenario.request.intent, key=key)}
    )
    pod = FixturePod(scenario)
    pod.connection = pod.register(workspace=tunnel_workspace)
    pump = asyncio.create_task(pod.pump())
    try:
        reply = await pod.receiver.receive(
            scenario.context, HEADERS, scenario.request.model_dump_json().encode()
        )
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
    if expected == "observed":
        assert confirmed(scenario, reply)
        assert scenario.owner.applications == 1
    else:
        assert pod.connection.outbound_queue.empty() and scenario.owner.applications == 0
    assert reply.outcome == expected and len(pod.lookups) == 1


@pytest.mark.parametrize(
    "earliest,latest,expected",
    [
        (999, 1001, (0, 2)),
        (-1001, -999, (-2, 0)),
        (1000, 1000, (1, 1)),
    ],
)
def test_interval_rounding_is_outward(earliest, latest, expected):
    assert utc_microsecond_interval(earliest, latest) == expected


@pytest.mark.parametrize("endpoints", [(2, 1), (True, 1), (0, 1.5), (0, 2**80)])
def test_invalid_raw_interval_is_refused(endpoints):
    with pytest.raises(ValueError, match="Invalid UTC interval"):
        utc_microsecond_interval(*endpoints)


@pytest.mark.parametrize(
    "edge,expected", [("inside", "observed"), ("lower", "unconfirmed"), ("upper", "unconfirmed")]
)
async def test_whole_interval_respects_nonzero_local_error(scenario, edge, expected):
    configure_clocks(scenario, host_us=0, project_us=200)
    reply = await scenario.launch.receive(scenario.target, scenario.request)
    instant = utc_us(scenario.clock.now)
    evidence = reply.evidence.model_copy(
        update={
            "observed_earliest": instant - (201 if edge == "lower" else 200),
            "observed_latest": instant + (201 if edge == "upper" else 200),
        }
    )
    wire = reply.model_copy(update={"evidence": evidence}).model_dump_json()
    calls = []

    def service(request):
        calls.append(request)
        return httpx.Response(200, content=wire)

    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(service),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        result = await client.send(scenario.request)
    assert result.outcome == expected
    assert confirmed(scenario, result) is (expected == "observed")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "reversed",
        "float",
        "bool",
        "string",
        "null",
        "overflow",
        "scalar",
        "missing_version",
    ],
)
async def test_malformed_interval_is_never_confirmed(scenario, fault):
    reply = await scenario.launch.receive(scenario.target, scenario.request)
    body = json.loads(reply.model_dump_json())
    evidence = body["evidence"]
    if fault == "missing":
        evidence.pop("observed_latest")
    elif fault == "reversed":
        evidence["observed_latest"] -= 1
    elif fault == "scalar":
        evidence["observed_at"] = scenario.clock.now.isoformat()
    elif fault == "missing_version":
        body.pop("version")
    else:
        evidence["observed_earliest"] = {
            "float": 1.5,
            "bool": True,
            "string": "1",
            "null": None,
            "overflow": 2**63,
        }[fault]
    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        assert (await client.send(scenario.request)).outcome == "unconfirmed"


@pytest.mark.parametrize("action", ["apply", "inspect"])
async def test_scalar_version_refusal_depends_on_dispatch_phase(scenario, action):
    pod = FixturePod(scenario)
    request = json.loads(scenario.request.model_dump_json())
    request["version"] = 1
    request["action"] = action
    with pytest.raises(UnsupportedNetworkChangeVersion):
        await pod.receiver.receive(scenario.context, HEADERS, json.dumps(request).encode())
    assert not pod.lookups and pod.connection.outbound_queue.empty()
    reply = await scenario.launch.receive(scenario.target, scenario.request)
    command = scenario.request
    if action == "inspect":
        command = command.model_copy(update={"action": action, "attempt_id": "inspect"})
        reply = await scenario.launch.receive(scenario.target, command)
    body = json.loads(reply.model_dump_json())
    body["version"] = body["request"]["version"] = 1
    body["evidence"].pop("observed_earliest")
    body["evidence"].pop("observed_latest")
    body["evidence"]["observed_at"] = scenario.clock.now.isoformat()
    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        result = await client.send(command)
    assert result.outcome == ("unconfirmed" if action == "apply" else "unsupported")
    assert result.evidence is None and not confirmed(scenario, result, command)
    assert scenario.owner.applications == 1


@pytest.mark.parametrize(
    "fault", ["unknown", "missing_bound", "negative", "bool", "float", "expired", "reversed"]
)
async def test_invalid_clock_guarantee_refuses_before_dispatch(scenario, monkeypatch, fault):
    guarantee = scenario.clock.project_guarantee
    guarantee = {
        "unknown": None,
        "missing_bound": replace(guarantee, error_us=None),
        "negative": replace(guarantee, error_us=-1),
        "bool": replace(guarantee, error_us=True),
        "float": replace(guarantee, error_us=1.5),
        "expired": replace(guarantee, valid_until_us=utc_us(scenario.clock.now) - 1),
        "reversed": replace(guarantee, valid_from_us=guarantee.valid_until_us + 1),
    }[fault]
    calls = []
    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(lambda request: calls.append(request)),
        clock=lambda: scenario.clock.now,
        clock_guarantee=guarantee,
    ) as client:
        assert (await client.send(scenario.request)).outcome == "clock_bound_unavailable"
    launch = LaunchNetworkChangeReceiver(
        scenario.owner, clock=lambda: scenario.clock.now, clock_guarantee=guarantee
    )
    assert (
        await launch.receive(scenario.target, scenario.request)
    ).outcome == "clock_bound_unavailable"
    timing = replace(scenario.owner.timing_for(scenario.request), project_clock=guarantee)
    monkeypatch.setattr(scenario.owner, "timing_for", lambda request: timing)
    assert (await scenario.launch.receive(scenario.target, scenario.request)).outcome == "rejected"
    assert not calls and scenario.owner.applications == 0


@pytest.mark.parametrize("shortfall_us,expected", [(700_000, "observed"), (800_002, "rejected")])
async def test_launch_tolerance_uses_both_distinct_clock_bounds(
    scenario, monkeypatch, shortfall_us, expected
):
    configure_clocks(scenario, host_us=100_000, project_us=300_000)
    expiry_us = utc_us(scenario.request.intent.expires_at) - shortfall_us
    timing = replace(
        scenario.owner.timing_for(scenario.request), expiry_earliest_ns=expiry_us * 1000
    )
    monkeypatch.setattr(scenario.owner, "timing_for", lambda request: timing)
    reply = await FixturePod(scenario).deliver(scenario.request)
    assert reply.outcome == expected
    assert scenario.owner.applications == (expected == "observed")
    if expected == "observed":
        assert utc_us(reply.evidence.accepted.expires_at) == expiry_us
    else:
        assert reply.evidence is None


@pytest.mark.parametrize(
    "fault", ["tolerance", "hard_cap", "overrun", "project_window", "missing_tolerance"]
)
async def test_unsafe_expiry_preflight_refuses_before_another_apply(scenario, monkeypatch, fault):
    error_us = 1_000_000 if fault == "hard_cap" else 250_000
    configure_clocks(scenario, host_us=error_us, project_us=error_us)
    timing = scenario.owner.timing_for(scenario.request)
    baseline = await scenario.launch.receive(scenario.target, scenario.request)
    assert baseline.outcome == "observed" and scenario.owner.applications == 1
    if fault in ("tolerance", "hard_cap"):
        shortfall_us = 1_000_002 if fault == "tolerance" else 2_000_001
        timing = replace(
            timing,
            expiry_earliest_ns=(utc_us(scenario.request.intent.expires_at) - shortfall_us) * 1000,
        )
    elif fault == "overrun":
        timing = replace(
            timing, expiry_latest_ns=utc_us(scenario.request.intent.expires_at) * 1000 + 1
        )
    elif fault == "project_window":
        timing = replace(
            timing,
            project_clock=replace(
                timing.project_clock, valid_until_us=utc_us(scenario.clock.now) - 1
            ),
        )
    elif fault == "missing_tolerance":
        monkeypatch.setattr(network_changes, "_clock_tolerance", lambda host, project: None)
    monkeypatch.setattr(scenario.owner, "timing_for", lambda request: timing)

    async def forbidden_apply(request):
        pytest.fail("Unsafe clock/expiry reached apply")

    monkeypatch.setattr(scenario.owner, "receive", forbidden_apply)
    request = scenario.request.model_copy(update={"attempt_id": "unsafe-timing"})
    reply = await scenario.launch.receive(scenario.target, request)
    assert reply.outcome == "rejected" and scenario.owner.applications == 1


async def test_conservative_expiry_rounds_down_and_duplicates_keep_it(scenario, monkeypatch):
    configure_clocks(scenario, host_us=1, project_us=1)
    deadline = utc_us(scenario.request.intent.expires_at)
    timing = replace(
        scenario.owner.timing_for(scenario.request),
        expiry_earliest_ns=deadline * 1000 - 1001,
        expiry_latest_ns=deadline * 1000,
    )
    monkeypatch.setattr(scenario.owner, "timing_for", lambda request: timing)
    first = await FixturePod(scenario).deliver(scenario.request)
    duplicate = scenario.request.model_copy(update={"attempt_id": "duplicate"})
    second = await FixturePod(scenario).deliver(duplicate)
    assert first.outcome == second.outcome == "observed"
    assert utc_us(first.evidence.accepted.expires_at) == deadline - 2
    assert second.evidence.accepted == first.evidence.accepted
    assert not confirmed(scenario, first) and scenario.owner.applications == 1


async def test_short_remote_evidence_is_observation_only_for_withdrawal(scenario):
    intent = scenario.request.intent
    shortened = scenario.clock.now + timedelta(seconds=10)
    scenario.owner.commands[intent.operation_id] = intent
    scenario.owner.accepted = replace(intent, expires_at=shortened)
    scenario.owner.expiry_intervals[intent.operation_id] = (utc_us(shortened) * 1000,) * 2
    scenario.owner.version = scenario.owner.applications = 1
    inspection = scenario.request.model_copy(
        update={"action": "inspect", "attempt_id": "withdrawal-proof"}
    )
    reply = await FixturePod(scenario).deliver(inspection)
    assert reply.outcome == "observed" and reply.evidence.accepted.expires_at == shortened
    assert reply.request == inspection and reply.request.intent == intent
    assert reply.evidence.effective_expires_at == shortened
    assert not confirmed(scenario, reply, inspection)
    assert scenario.owner.inspections == scenario.owner.applications == 1


async def test_clock_failure_after_possible_mutation_is_unconfirmed(scenario, monkeypatch):
    original = scenario.owner.receive

    async def lose_guarantee(request):
        result = await original(request)
        scenario.launch._clock_guarantee = None
        return result

    monkeypatch.setattr(scenario.owner, "receive", lose_guarantee)
    reply = await FixturePod(scenario).deliver(scenario.request)
    assert reply.outcome == "unconfirmed" and scenario.owner.applications == 1


@pytest.mark.parametrize("phase", ["before", "after"])
async def test_clock_reader_failure_keeps_mutation_phase(scenario, monkeypatch, phase):
    state = {"failed": phase == "before"}
    original = scenario.owner.receive

    def read_clock():
        if state["failed"]:
            raise RuntimeError("Clock source unavailable")
        return scenario.clock.now

    async def apply_then_fail_clock(request):
        result = await original(request)
        state["failed"] = True
        return result

    monkeypatch.setattr(scenario.owner, "receive", apply_then_fail_clock)
    launch = LaunchNetworkChangeReceiver(
        scenario.owner, clock=read_clock, clock_guarantee=scenario.clock.host_guarantee
    )
    reply = await launch.receive(scenario.target, scenario.request)
    assert reply.outcome == ("clock_bound_unavailable" if phase == "before" else "unconfirmed")
    assert scenario.owner.applications == (0 if phase == "before" else 1)


async def test_lost_host_utc_refuses_renewal_but_withdraws_once_pending(scenario):
    original = scenario.request.intent
    assert (await FixturePod(scenario).deliver(scenario.request)).outcome == "observed"
    retained_expiry = scenario.owner.expiry_intervals[original.operation_id]
    scenario.clock.host_guarantee = None
    scenario.launch = LaunchNetworkChangeReceiver(scenario.owner, clock=lambda: scenario.clock.now)
    renewal = NetworkChangeRequest(
        attempt_id="renewal",
        action="apply",
        intent=replace(
            original,
            operation_id="renewal",
            expected_version=1,
            request_id="new-request",
        ),
    )
    assert (await FixturePod(scenario).deliver(renewal)).outcome == "clock_bound_unavailable"
    assert scenario.owner.applications == 1 and "renewal" not in scenario.owner.commands
    withdrawal = NetworkChangeRequest(
        attempt_id="withdraw",
        action="apply",
        intent=replace(
            original,
            operation_id="withdraw",
            expected_version=1,
            expires_at=None,
        ),
    )
    for request in (
        withdrawal,
        withdrawal.model_copy(update={"attempt_id": "duplicate"}),
        withdrawal.model_copy(update={"attempt_id": "inspect", "action": "inspect"}),
    ):
        reply = await FixturePod(scenario).deliver(request)
        assert reply.outcome == "unconfirmed" and reply.evidence is None
        assert not confirmed(scenario, reply, request)
    assert scenario.owner.applications == 2 and scenario.owner.inspections == 0
    assert scenario.owner.expiry_intervals[original.operation_id] == retained_expiry
    assert scenario.owner.commands[original.operation_id] == original


@pytest.mark.parametrize("fault", ["launch", "grant"])
async def test_clockless_withdrawal_keeps_exact_binding(scenario, fault):
    await FixturePod(scenario).deliver(scenario.request)
    original = scenario.request.intent
    withdrawal = replace(original, operation_id="withdraw", expected_version=1, expires_at=None)
    if fault == "launch":
        withdrawal = replace(
            withdrawal,
            destination=replace(
                withdrawal.destination, launch=LaunchIdentity("other", "generation")
            ),
        )
    else:
        withdrawal = replace(withdrawal, key=replace(withdrawal.key, grant_id="other"))
    scenario.clock.host_guarantee = None
    scenario.launch = LaunchNetworkChangeReceiver(scenario.owner, clock=lambda: scenario.clock.now)
    request = NetworkChangeRequest(attempt_id="withdrawal", action="apply", intent=withdrawal)
    pod = FixturePod(scenario)
    reply = await pod.receiver.receive(
        scenario.context, HEADERS, request.model_dump_json().encode()
    )
    assert pod.connection.outbound_queue.empty()
    assert reply.outcome in ("rejected", "unconfirmed") and reply.evidence is None
    assert scenario.owner.applications == 1 and not confirmed(scenario, reply, request)


@pytest.mark.parametrize("replayed_nonce", [False, True])
async def test_clockless_closed_reply_is_never_acknowledged(scenario, monkeypatch, replayed_nonce):
    await FixturePod(scenario).deliver(scenario.request)
    withdrawal = NetworkChangeRequest(
        attempt_id="closed",
        action="apply",
        intent=replace(
            scenario.request.intent,
            operation_id="withdraw",
            expected_version=1,
            expires_at=None,
        ),
    )
    old = await FixturePod(scenario).deliver(withdrawal)
    assert old.outcome == "observed" and confirmed(scenario, old, withdrawal)
    scenario.clock.host_guarantee = None
    scenario.launch = LaunchNetworkChangeReceiver(scenario.owner, clock=lambda: scenario.clock.now)

    async def stale_closed(request):
        return old if replayed_nonce else old.model_copy(update={"request": request})

    monkeypatch.setattr(scenario.owner, "receive", stale_closed)
    retry = withdrawal.model_copy(update={"attempt_id": "new-withdrawal-call"})
    reply = await FixturePod(scenario).deliver(retry)
    assert reply.outcome == "unconfirmed" and reply.evidence is None
    assert scenario.owner.applications == 2 and not confirmed(scenario, reply, retry)


@pytest.mark.parametrize("action", ["apply", "inspect"])
async def test_repeated_earlier_nonce_cannot_answer_new_calls(scenario, action):
    old_request = scenario.request
    old = await FixturePod(scenario).deliver(old_request)
    if action == "inspect":
        old_request = old_request.model_copy(
            update={"action": "inspect", "attempt_id": "old-read"}
        )
        old = await FixturePod(scenario).deliver(old_request)
    current = replace(
        old_request.intent, operation_id="withdrawal", expected_version=1, expires_at=None
    )
    assert not confirms_network_change(
        current,
        old_request,
        old,
        not_before=scenario.clock.now,
        now=scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    )
    calls = []

    def old_response(request):
        calls.append(request)
        return httpx.Response(200, content=old.model_dump_json())

    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(old_response),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        for attempt in ("new-call", "next-call"):
            request = old_request.model_copy(update={"attempt_id": attempt})
            assert (await client.send(request)).outcome == "unconfirmed"
            assert request.intent.operation_id == old_request.intent.operation_id
    assert len(calls) == 2 and scenario.owner.applications == 1


@pytest.mark.parametrize("action", ["apply", "inspect"])
async def test_pending_operation_change_refuses_reply_with_matching_attempt(scenario, action):
    previous = scenario.request
    old = await FixturePod(scenario).deliver(previous)
    if action == "inspect":
        previous = previous.model_copy(update={"action": action, "attempt_id": "inspection"})
        old = await FixturePod(scenario).deliver(previous)
    assert confirmed(scenario, old, previous)
    current = replace(previous.intent, operation_id="replacement")
    command = previous.model_copy(update={"intent": current})
    assert old.request.attempt_id == command.attempt_id and old.request.action == command.action
    assert not confirms_network_change(
        current,
        command,
        old,
        not_before=scenario.clock.now,
        now=scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    )
    calls = []

    def old_response(request):
        calls.append(request)
        return httpx.Response(200, content=old.model_dump_json())

    async with HttpNetworkChanges(
        token=TOKEN,
        transport=httpx.MockTransport(old_response),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        reply = await client.send(command)
    assert reply.outcome == "unconfirmed" and reply.evidence is None
    assert len(calls) == scenario.owner.applications == 1


async def test_plane_all_uses_same_interval_receiver_without_service_request(scenario):
    configure_clocks(scenario, host_us=100, project_us=200)
    pod = FixturePod(scenario)
    for request in (
        scenario.request,
        scenario.request.model_copy(update={"action": "inspect", "attempt_id": "in-process-read"}),
    ):
        pump = asyncio.create_task(pod.pump())
        try:
            reply = await pod.receiver.receive(
                scenario.context, HEADERS, request.model_dump_json().encode()
            )
            await pump
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        assert reply.outcome == "observed" and reply.request == request
        assert reply.evidence.observed_earliest < reply.evidence.observed_latest
        assert not confirmed(scenario, reply, request)
    assert not pod.service_calls and len(pod.lookups) == 2
    assert scenario.owner.inspections == scenario.owner.applications == 1


def test_bounded_immutable_wire_round_trip(scenario):
    wire = scenario.request.model_dump_json()
    assert NetworkChangeRequest.model_validate_json(wire) == scenario.request
    assert "monotonic" not in wire and "TrustedHostBinding" not in wire
    with pytest.raises(ValidationError):
        scenario.request.action = "inspect"
    for field, value in (
        ("version", 1),
        ("binding", {}),
        ("attempt_id", "x" * 257),
        ("host_bound_us", 0),
        ("project_bound_us", 0),
    ):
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


async def test_concurrent_pods_preserve_each_attempt(scenario):
    first, second = FixturePod(scenario), FixturePod(scenario)
    duplicate = scenario.request.model_copy(update={"attempt_id": "other-pod"})
    replies = await asyncio.gather(first.deliver(scenario.request), second.deliver(duplicate))
    assert all(
        confirmed(scenario, reply, command)
        for reply, command in zip(replies, (scenario.request, duplicate), strict=True)
    )
    assert replies[0].request == scenario.request and replies[1].request == duplicate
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

    owner = SimpleNamespace(
        target=scenario.target, receive=forbidden_apply, timing_for=scenario.owner.timing_for
    )
    if support == "unimplemented":

        async def unsupported_inspection(request):
            raise NotImplementedError

        owner.inspect_sandbox_network_change = unsupported_inspection
    scenario.launch = LaunchNetworkChangeReceiver(
        owner, clock=lambda: scenario.clock.now, clock_guarantee=scenario.clock.host_guarantee
    )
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
        405,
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
        token=TOKEN,
        transport=httpx.MockTransport(service),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        reply = await client.send(scenario.request)
    expected = "unsupported" if fault in (404, 405, 501) else "unconfirmed"
    if fault in (401, 403, 422):
        expected = "rejected"
    assert reply.outcome == expected
    assert not confirmed(scenario, reply)
    assert len(calls) == 1 and scenario.owner.applications == 0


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
        token=TOKEN,
        transport=httpx.MockTransport(pod.service),
        clock=lambda: scenario.clock.now,
        clock_guarantee=scenario.clock.project_guarantee,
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
                "observed_earliest": utc_us(scenario.clock.now) + (-1 if fault == "stale" else 1),
                "observed_latest": utc_us(scenario.clock.now) + (-1 if fault == "stale" else 1),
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
        clock_guarantee=scenario.clock.project_guarantee,
    ) as client:
        assert (await client.send(scenario.request)).outcome == "unconfirmed"


async def test_only_trusted_dispatch_launch_can_select_owner(scenario):
    foreign = replace(scenario.target, owner_id="foreign")
    reply = await scenario.launch.receive(foreign, scenario.request)
    assert reply.outcome == "rejected" and scenario.owner.applications == 0


async def test_uninvoked_receivers_have_no_work(scenario):
    pod = FixturePod(scenario)
    assert pod.service_calls == pod.lookups == []
    assert scenario.owner.commands == {} and scenario.owner.applications == 0
    assert pod.connection.outbound_queue.empty() and not pod.connection.in_flight
