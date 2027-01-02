"""Portable evidence over the real isolated launch adapter and HTTP/TCP gates."""

import asyncio
import json
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from omnigent.host.grant_binding import GrantBindingError
from omnigent.host.network_control import change_confirmed
from omnigent.planes.grant_confirmations import AuthenticatedNetworkChanges, RemoteGrantOperations
from omnigent.planes.grant_operations import GrantOperationError, _clock_tolerance
from omnigent.planes.network_changes import (
    AuthenticatedProjectService,
    LaunchNetworkChangeReceiver,
    NetworkChangeEvidence,
    NetworkChangeReply,
    RunnerNetworkTarget,
    TrustedClockGuarantee,
    TrustedLaunchTiming,
    _utc_us,
    project_intent_to_wire,
)
from omnigent.server.auth import LEVEL_READ
from tests.host import test_grant_binding_operations
from tests.host.test_grant_binding_operations import _commit_withdrawal, _count_inspections
from tests.host.test_grant_binding_operations import ca_paths as ca_paths
from tests.host.test_grant_binding_operations import capability as capability
from tests.host.test_grant_binding_operations import echo_server as echo_server
from tests.host.test_grant_binding_operations import grant_duration as grant_duration
from tests.host.test_grant_binding_operations import grant_request as grant_request
from tests.host.test_grant_binding_operations import local_destination as local_destination
from tests.host.test_grant_binding_operations import monotonic_anchor as monotonic_anchor
from tests.host.test_grant_binding_operations import provider_limit as provider_limit
from tests.host.test_grant_binding_operations import real_launch as real_launch
from tests.host.test_grant_binding_operations import tcp_route as tcp_route
from tests.planes.test_grant_operations import authenticated, command
from tests.planes.test_network_changes import HEADERS, FixturePod

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
owner_context = test_grant_binding_operations.current


@pytest.fixture
def broker_dir():
    with tempfile.TemporaryDirectory(prefix="tcp-") as directory:
        yield Path(directory)


@pytest.fixture(params=[(0, 0), (0.125, 125_000)], ids=["zero-error", "bounded-error"])
def clock_bounds(request):
    return request.param


@pytest.fixture
def host_skew(clock_bounds):
    return clock_bounds[0]


@pytest.fixture
def project_bound(clock_bounds):
    return clock_bounds[1]


@pytest.fixture
def current(owner_context, grant_duration):
    return replace(
        owner_context,
        limits=replace(owner_context.limits, max_duration=timedelta(seconds=grant_duration)),
    )


class BoundLaunchOwner:
    """Trusted test launch registration; all monotonic values remain at this owner."""

    def __init__(self, state, target, project_clock):
        self.state, self.target, self.project_clock = state, target, project_clock
        self.bindings, self.intents, self.timings = {}, {}, {}

    def pin(self, intent):
        # This is authenticated control metadata, not a command decoded from JSON.
        binding = self.state.adapter.bind(intent)
        self.intents[intent.operation_id] = intent
        self.bindings[intent.operation_id] = binding
        lower = upper = None
        if binding.change.expires_at is not None:
            # Pure local preflight for the exact retained deadline and correlation.
            lower, upper = self.state.adapter._utc_interval(binding.change.expires_at)
        timing = TrustedLaunchTiming(
            project_intent_to_wire(intent),
            self.project_clock,
            None if lower is None else lower * 1000,
            None if upper is None else upper * 1000,
        )
        self.timings[project_intent_to_wire(intent)] = timing
        return binding

    def timing_for(self, request):
        return self.timings.get(request.intent)

    async def receive(self, request):
        return self.observe(request, inspect_only=False)

    async def inspect_sandbox_network_change(self, request):
        return self.observe(request, inspect_only=True)

    def observe(self, request, *, inspect_only):
        state = self.state
        intent = self.intents.get(request.intent.operation_id)
        if intent is None or project_intent_to_wire(intent) != request.intent:
            return NetworkChangeReply(request=request, outcome="rejected")
        binding = self.bindings[intent.operation_id]
        try:
            observed = (
                state.adapter.inspect_sandbox_network_change(intent, binding)
                if inspect_only
                else state.adapter.apply_sandbox_network_change(intent, binding)
            )
        except GrantBindingError:
            return NetworkChangeReply(request=request, outcome="rejected")
        if observed is None or not change_confirmed(binding.change, observed):
            return NetworkChangeReply(request=request, outcome="unconfirmed")
        try:
            exported = state.adapter.export_observation_interval(intent, binding, observed)
        except GrantBindingError:
            return NetworkChangeReply(request=request, outcome="unconfirmed")
        actual = (
            None
            if exported.expires_at_us is None
            else EPOCH + timedelta(microseconds=exported.expires_at_us)
        )
        timing = self.timings[request.intent]
        if exported.latest_expiry_us is not None and (
            timing.expiry_latest_ns is None
            or exported.latest_expiry_us * 1000 > timing.expiry_latest_ns
        ):
            return NetworkChangeReply(request=request, outcome="unconfirmed")
        return NetworkChangeReply(
            request=request,
            outcome="observed",
            evidence=NetworkChangeEvidence(
                accepted=replace(request.intent, expires_at=actual),
                resulting_version=observed.grant.version,
                observed_earliest=exported.earliest_us,
                observed_latest=exported.latest_us,
                remaining_access=observed.remaining_access,
                effective_expires_at=actual,
                affected_traffic_stopped=observed.affected_traffic_stopped,
            ),
        )


@pytest.fixture(params=["http", "in_process"])
async def remote(request, real_launch, host_skew, project_bound):
    state = real_launch
    target = RunnerNetworkTarget(state.intent.key, state.target, "owner")
    epoch = _utc_us(state.reading[0].wall)
    # These are explicit test guarantees for the whole widened call and expiry.
    project_clock = TrustedClockGuarantee(project_bound, epoch - 120_000_000, epoch + 120_000_000)
    host_clock = TrustedClockGuarantee(
        state.adapter.host_clock_bound_us, epoch - 120_000_000, epoch + 60_000_000
    )
    owner = BoundLaunchOwner(state, target, project_clock)
    owner.pin(state.intent)
    timings = dict(owner.timings)
    scenario = SimpleNamespace(
        target=target,
        owner=owner,
        context=AuthenticatedProjectService(target.key.workspace_id, target.key.project_id),
        clock=SimpleNamespace(now=state.reading[0].wall, project_guarantee=project_clock),
        launch=LaunchNetworkChangeReceiver(
            owner, clock=lambda: state.reading[0].wall, clock_guarantee=host_clock
        ),
    )
    pod = FixturePod(scenario)
    calls, replies = [], []

    async def send(message):
        assert not state.store.in_transaction
        scenario.clock.now = state.reading[0].wall
        calls.append(message)
        if request.param == "http":
            reply = await pod.deliver(message)
        else:
            pump = asyncio.create_task(pod.pump())
            try:
                reply = await pod.receiver.receive(
                    scenario.context, HEADERS, message.model_dump_json().encode()
                )
                await pump
            finally:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
        replies.append(reply)
        return reply

    boundary = AuthenticatedNetworkChanges(scenario.context, target, send, host_clock, timings.get)
    operations = RemoteGrantOperations(
        state.operations,
        boundary,
        clock=lambda: state.reading[0].wall,
        clock_guarantee=project_clock,
    )
    original_allowed = state.allowed

    async def allowed(*args, **kwargs):
        result = await original_allowed(*args, **kwargs)
        if state.mode == "named-tcp":
            broker = state.owned.enforcement
            with broker._condition:
                assert broker._condition.wait_for(lambda: not broker._policy_streams, timeout=3)
        return result

    state.allowed = allowed
    return SimpleNamespace(
        transport=request.param,
        state=state,
        owner=owner,
        timings=timings,
        scenario=scenario,
        pod=pod,
        boundary=boundary,
        operations=operations,
        project_clock=project_clock,
        calls=calls,
        replies=replies,
        send=send,
    )


def register(remote):
    intent = remote.state.store.record.intent
    remote.owner.pin(intent)
    remote.timings.update(remote.owner.timings)


def replace_sender(remote, send, **kwargs):
    remote.boundary = replace(remote.boundary, send=send, **kwargs)
    remote.operations = RemoteGrantOperations(
        remote.state.operations,
        remote.boundary,
        clock=lambda: remote.state.reading[0].wall,
        clock_guarantee=remote.project_clock,
    )


async def deliver(
    remote, *, retry=False, acknowledgement="remote-ack", actor=None, operation=None
):
    state = remote.state
    return await remote.operations.apply_pending(
        authenticated(actor or state.reviewer),
        state.intent.key,
        operation or state.store.record.pending_operation or state.intent.operation_id,
        acknowledgement,
        retry=retry,
    )


@pytest.mark.parametrize(
    "clock_bounds,monotonic_anchor,grant_duration",
    [
        pytest.param((0, 0), 100, 30, id="aligned"),
        pytest.param((0.125, 125_000), 100, 30, id="bounded-error"),
        pytest.param((0.25, 250_000), 100, 30.1, id="fractional-duration"),
        pytest.param((0.125, 125_000), 100.01, 30, id="fractional-anchor"),
    ],
    indirect=["clock_bounds"],
)
async def test_same_real_grant_local_remote_lower_expiry_and_read_only_inspection(
    remote, monkeypatch
):
    state = remote.state
    inspections = _count_inspections(monkeypatch, state.provider)
    assert not await state.allowed()
    before = len(state.store.lookups)
    receipt = await deliver(remote)
    assert (
        receipt.confirmation == "confirmed"
        and receipt.refusal is None
        and receipt.may_have_applied
    )
    assert len(state.store.lookups) == before + 2 and len(inspections) == 1
    assert state.store.record.last_acknowledged_version == 1
    assert state.store.current.provider.version == 0
    assert not state.store.record.requires_withdrawal
    assert receipt.actual_expires_at <= state.intent.expires_at and await state.allowed()
    evidence = remote.replies[-1].evidence
    assert receipt.actual_expires_at == evidence.effective_expires_at
    tolerance = _clock_tolerance(
        remote.boundary.launch_clock.error_us, remote.project_clock.error_us
    )
    assert tolerance is not None
    assert 0 <= _utc_us(state.intent.expires_at) - _utc_us(receipt.actual_expires_at) <= tolerance
    assert "last_acknowledged_version" not in remote.calls[-1].model_dump_json()
    assert remote.calls[-1].intent == project_intent_to_wire(state.intent)
    assert await deliver(remote) == receipt and len(inspections) == 1
    local_observation = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    exported = state.adapter.export_observation_interval(
        state.intent, state.binding, local_observation
    )
    assert _utc_us(receipt.actual_expires_at) == exported.expires_at_us
    assert exported.latest_expiry_us <= _utc_us(state.intent.expires_at)
    assert exported.latest_expiry_us <= remote.boundary.launch_clock.valid_until_us
    local = state.operations.inspect(
        authenticated(state.reviewer), state.intent.key, state.binding, local_observation
    )
    assert local.confirmation == "confirmed" and local.effective
    assert 0 <= _utc_us(state.intent.expires_at) - _utc_us(local.actual_expires_at) <= tolerance
    assert local.actual_expires_at <= receipt.actual_expires_at <= state.intent.expires_at
    nominal = _utc_us(state.binding.bound_expires_at)
    assert (
        0 <= nominal - _utc_us(receipt.actual_expires_at) <= remote.boundary.launch_clock.error_us
    )
    assert (
        0
        <= nominal - _utc_us(local.actual_expires_at)
        <= (remote.boundary.launch_clock.error_us + remote.project_clock.error_us)
    )
    before = state.store.commit_calls
    monkeypatch.setattr(
        state.provider, "change", lambda *_: pytest.fail("read-only inspection mutated")
    )
    inspection = await remote.operations.inspect(authenticated(state.reviewer), state.intent.key)
    assert inspection.confirmation == "confirmed" and inspection.effective
    assert inspection.actual_expires_at == receipt.actual_expires_at
    assert state.store.commit_calls == before and remote.calls[-1].action == "inspect"


@pytest.mark.parametrize("fault", ["lost", "nonce", "v1", "bare_success", "late", "interval"])
async def test_ambiguous_reply_stays_pending_and_inspection_never_resends(
    remote, monkeypatch, fault
):
    state = remote.state
    inspections = _count_inspections(monkeypatch, state.provider)

    async def faulty(message):
        reply = await remote.send(message)
        if fault == "lost":
            raise ConnectionError("lost reply")
        if fault == "nonce":
            return reply.model_copy(
                update={"request": message.model_copy(update={"attempt_id": "old"})}
            )
        if fault == "v1":
            return reply.model_copy(update={"version": 1})
        if fault == "bare_success":
            return reply.model_copy(update={"evidence": None})
        if fault == "late":
            state.advance(31)
            return reply
        return reply.model_copy(
            update={
                "evidence": reply.evidence.model_copy(
                    update={
                        "observed_earliest": reply.evidence.observed_earliest - 1_000_000,
                    }
                )
            }
        )

    replace_sender(remote, faulty)
    assert await deliver(remote) is None
    assert state.store.record.pending_operation == state.intent.operation_id
    assert (
        "remote-ack" not in state.store.receipts
        and state.store.record.last_acknowledged_version == 0
    )
    assert not state.operations.inspect(authenticated(state.reviewer), state.intent.key).effective
    if fault == "late":
        assert not await state.allowed()
        return
    replace_sender(remote, remote.send)
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("inspection resent"))
    assert (await deliver(remote, retry=True)).confirmation == "confirmed"
    assert remote.calls[-1].attempt_id != remote.calls[0].attempt_id
    assert (
        remote.calls[-1].intent == remote.calls[0].intent and remote.calls[-1].action == "inspect"
    )
    assert len(inspections) == 2


@pytest.mark.parametrize("clock_bounds", [(0.125, 125_000)], indirect=True)
@pytest.mark.parametrize("fault", ["unimplemented", "reply_version", "echo_version"])
async def test_post_dispatch_ambiguity_never_acknowledges_or_resends(remote, monkeypatch, fault):
    state = remote.state
    before = state.store.record, dict(state.store.receipts), state.store.commit_calls
    inspections = _count_inspections(monkeypatch, state.provider)
    writes = []
    change = state.provider.change

    def counted(value):
        writes.append(value)
        return change(value)

    monkeypatch.setattr(state.provider, "change", counted)
    if remote.transport == "http":
        service = remote.pod.service

        async def interrupted(request):
            response = await service(request)
            assert response.status_code == 200
            if fault == "unimplemented":
                raise NotImplementedError("Applied but reply unavailable")
            payload = json.loads(response.content)
            envelope = payload if fault == "reply_version" else payload["request"]
            envelope["version"] = "unreadable"
            return httpx.Response(200, json=payload)

        monkeypatch.setattr(remote.pod, "service", interrupted)
    else:
        receive = remote.owner.receive

        async def interrupted(message):
            reply = await receive(message)
            if fault == "unimplemented":
                raise NotImplementedError("Applied but reply unavailable")
            if fault == "reply_version":
                return reply.model_copy(update={"version": 3})
            return reply.model_copy(update={"request": message.model_copy(update={"version": 3})})

        monkeypatch.setattr(remote.owner, "receive", interrupted)
    assert await deliver(remote) is None
    assert len(remote.calls) == len(writes) == len(inspections) == 1
    assert remote.calls[0].action == "apply"
    assert remote.replies[-1].outcome == "unconfirmed"
    assert remote.replies[-1].evidence is None
    assert (state.store.record, state.store.receipts, state.store.commit_calls) == before
    assert state.store.record.pending_operation == state.intent.operation_id
    assert state.store.record.last_acknowledged_version == 0
    assert not state.operations.inspect(authenticated(state.reviewer), state.intent.key).effective
    assert await state.allowed()
    assert len(remote.calls) == len(writes) == len(inspections) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "authority",
        "revision",
        "pending",
        "launch",
        "version",
        "ack_version",
        "permission",
        "project_clock",
    ],
)
async def test_original_project_fences_are_checked_inside_conditional_ack(remote, fault):
    state = remote.state

    async def changed(message):
        reply = await remote.send(message)
        if fault == "authority":
            state.store.current = replace(state.store.current, eligible_reviewer_ids=frozenset())
        elif fault == "permission":
            state.store.actors[state.reviewer.key] = replace(
                state.reviewer, caller=replace(state.reviewer.caller, level=LEVEL_READ)
            )
        elif fault == "project_clock":
            state.store.project_clock_bound_us += 1
        elif fault in ("revision", "pending", "ack_version"):
            changes = (
                {"revision": state.store.record.revision + 1}
                if fault == "revision"
                else (
                    {"pending_operation": "superseding-operation"}
                    if fault == "pending"
                    else {"last_acknowledged_version": 1}
                )
            )
            state.store.record = replace(state.store.record, **changes)
        elif fault == "launch":
            accepted = reply.evidence.accepted
            reply = reply.model_copy(
                update={
                    "evidence": reply.evidence.model_copy(
                        update={
                            "accepted": replace(
                                accepted,
                                destination=replace(
                                    accepted.destination,
                                    launch=replace(
                                        accepted.destination.launch, generation="other"
                                    ),
                                ),
                            )
                        }
                    )
                }
            )
        else:
            reply = reply.model_copy(
                update={"evidence": reply.evidence.model_copy(update={"resulting_version": 2})}
            )
        return reply

    replace_sender(remote, changed)
    if fault in ("launch", "version"):
        assert await deliver(remote) is None
    else:
        reason = {
            "authority": "authority_lost",
            "permission": "unauthorized",
            "project_clock": "project_clock_bound_unavailable",
        }.get(fault, "conditional_conflict")
        with pytest.raises(
            GrantOperationError,
            match=f"^{reason}$",
        ) as failure:
            await deliver(remote)
        assert failure.value.may_have_applied
    assert state.store.record.pending_operation is not None
    assert "remote-ack" not in state.store.receipts


@pytest.mark.parametrize("saved", [False, True], ids=["new-ack", "saved-ack"])
async def test_pending_delivery_rechecks_approval_authority(remote, saved):
    state = remote.state
    if saved:
        assert (await deliver(remote)).confirmation == "confirmed"
    state.store.current = replace(state.store.current, eligible_reviewer_ids=frozenset())
    before = state.store.record, dict(state.store.receipts), list(state.store.audit)
    calls, commits = len(remote.calls), state.store.commit_calls
    lookups = len(state.store.lookups)
    with pytest.raises(GrantOperationError, match=r"^authority_lost$"):
        await deliver(remote, operation=state.intent.operation_id)
    assert (state.store.record, state.store.receipts, state.store.audit) == before
    assert len(remote.calls) == calls and state.store.commit_calls == commits
    assert len(state.store.lookups) == lookups + 1


async def test_stale_request_and_matching_reply_cannot_replace_newer_recorded_attempt(remote):
    state = remote.state
    actor = authenticated(state.reviewer)
    found = state.operations._pending(
        actor, state.intent.key, state.intent.operation_id, "ack", retry=False
    )
    old = remote.operations._begin(found, state.intent, "apply")
    old_reply = await remote.send(old.request)
    current = remote.operations._begin(found, state.intent, "inspect")
    assert current.request.attempt_id != old.request.attempt_id
    assert old_reply.request == old.request
    assert remote.operations._verify(old, old_reply) is None
    confirmation = remote.operations._confirmation(current, old_reply.evidence)
    with pytest.raises(GrantOperationError, match="stale_attempt"):
        state.operations.confirm(
            actor,
            state.intent.key,
            state.intent.operation_id,
            "ack",
            confirmation,
            expected_record=old.record,
            attempt_is_current=lambda: remote.operations._attempt is old,
        )
    assert state.store.record.pending_operation == state.intent.operation_id
    assert "ack" not in state.store.receipts
    assert (await deliver(remote, retry=True)).confirmation == "confirmed"


@pytest.mark.parametrize("phase", ["reply", "commit"])
async def test_late_grant_never_reenables_pending_withdrawal(remote, phase):
    state = remote.state

    def withdraw():
        state.store.before_commit = None
        _commit_withdrawal(state, "withdrawal")

    async def delayed(message):
        reply = await remote.send(message)
        if phase == "reply":
            withdraw()
        else:
            state.store.before_commit = withdraw
        return reply

    replace_sender(remote, delayed)
    with pytest.raises(GrantOperationError, match="conditional_conflict"):
        await deliver(remote)
    assert (
        state.store.record.status == "revoking"
        and state.store.record.pending_operation == "withdrawal"
    )
    assert (
        state.store.record.last_acknowledged_version == 0
        and "remote-ack" not in state.store.receipts
    )
    result = state.operations.inspect(authenticated(state.reviewer), state.intent.key)
    assert not result.effective and result.confirmation == "pending"


async def test_exact_lost_approval_allows_fresh_authorized_withdrawal_recovery(remote):
    state = remote.state
    stale = _commit_withdrawal(state, "stale-withdrawal")
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is not None
    assert await state.allowed()
    register(remote)
    requester = state.store.current.requester
    assert await deliver(remote, actor=requester) is None
    assert state.store.record.last_acknowledged_version == 0 and stale.expected_version == 0
    correction = replace(
        command(state.store, requester, "recover_revoke", "correction"),
        expected_pending_operation=stale.operation_id,
        expected_provider_version=1,
    )
    assert (
        await remote.operations.recover_revoke(authenticated(requester), correction)
    ).confirmation == "pending"
    assert (
        remote.calls[-1].action == "inspect"
        and remote.calls[-1].intent.operation_id == state.intent.operation_id
    )
    assert state.store.record.intent.expected_version == 1
    register(remote)
    receipt = await deliver(remote, actor=requester, acknowledgement="correction-ack")
    assert receipt.confirmation == "confirmed" and receipt.status == "revoked"
    assert not await state.allowed() and state.store.record.last_acknowledged_version == 2


async def test_expiry_advances_host_beyond_pending_version_without_guessing(remote):
    state = remote.state
    stale = _commit_withdrawal(state, "stale-withdrawal")
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is not None
    state.advance(31)
    assert not await state.allowed()
    register(remote)
    requester = state.store.current.requester
    assert await deliver(remote, actor=requester) is None
    assert await deliver(remote, actor=requester, retry=True) is None
    assert state.store.record.pending_operation == stale.operation_id
    assert state.store.record.last_acknowledged_version == stale.expected_version == 0
    assert state.store.current.provider.version == 0
    assert not state.operations.inspect(
        authenticated(requester), state.intent.key
    ).revocation_complete


@pytest.mark.parametrize("clock_loss", ["host", "project"])
@pytest.mark.parametrize("phase", ["grant", "renewal"])
async def test_clock_loss_refuses_grant_and_renewal_before_mutation(
    remote, monkeypatch, clock_loss, phase
):
    state = remote.state
    if phase == "renewal":
        assert (await deliver(remote)).confirmation == "confirmed"
        state.advance(1)
        requester = state.store.current.requester
        renewal = replace(
            state.store.record.request,
            request_id="renewal",
            previous_request_id=state.store.record.request.request_id,
            requested_at=state.reading[0].wall,
            expires_at=state.store.record.request.expires_at + timedelta(seconds=1),
            expected_version=state.store.record.last_acknowledged_version,
        )
        state.operations.execute(
            authenticated(requester),
            command(state.store, requester, "request", "renewal-request", renewal),
        )
        state.operations.execute(
            authenticated(state.reviewer),
            command(state.store, state.reviewer, "approve", "renewal-approval"),
        )
    if clock_loss == "host":
        replace_sender(remote, remote.send, launch_clock=None)
    else:
        remote.project_clock = None
        state.store.project_clock_bound_us = None
        replace_sender(remote, remote.send)
    before = (len(remote.calls), state.store.commit_calls)
    monkeypatch.setattr(
        state.provider, "change", lambda *_: pytest.fail("clockless renewal mutated")
    )
    with pytest.raises(GrantOperationError, match="clock_bound_unavailable") as refusal:
        await deliver(remote, acknowledgement="renewal-ack")
    assert not refusal.value.may_have_applied
    assert (len(remote.calls), state.store.commit_calls) == before


async def test_one_authorized_withdrawal_without_host_utc_stays_pending(remote, monkeypatch):
    state = remote.state
    assert (await deliver(remote)).confirmation == "confirmed"
    original_expiry = state.binding.change.expires_at
    _commit_withdrawal(state, "withdrawal")
    register(remote)
    requester = state.store.current.requester
    state.adapter._clock_failed = True
    remote.scenario.launch = LaunchNetworkChangeReceiver(
        remote.owner, clock=lambda: state.reading[0].wall, clock_guarantee=None
    )
    replace_sender(remote, remote.send, launch_clock=None)
    writes = []
    original = state.provider.change

    def change(value):
        writes.append(value)
        return original(value)

    monkeypatch.setattr(state.provider, "change", change)
    receipt = await deliver(remote, actor=requester, acknowledgement="withdrawal-ack")
    assert receipt.confirmation == "pending" and receipt.refusal == "host_clock_bound_unavailable"
    assert receipt.may_have_applied and state.store.record.requires_withdrawal
    assert (
        state.store.record.pending_operation == "withdrawal"
        and state.store.record.last_acknowledged_version == 1
    )
    assert not await state.allowed() and len(writes) == 1
    assert await deliver(remote, actor=requester, acknowledgement="withdrawal-ack") == receipt
    assert len(writes) == 1 and state.binding.change.expires_at == original_expiry
    with pytest.raises(GrantOperationError, match="withdrawal_required"):
        await deliver(remote, actor=requester, acknowledgement="other-ack", retry=True)
    assert not (
        await remote.operations.inspect(authenticated(requester), state.intent.key)
    ).revocation_complete


@pytest.mark.parametrize("edge", ["at_limit", "beyond_limit"])
@pytest.mark.parametrize("clock_bounds", [(0, 0), (0.125, 125_000), (0.5, 500_000)], indirect=True)
async def test_conservative_remote_lower_is_compared_once_at_tolerance(remote, edge):
    state = remote.state
    tolerance = _clock_tolerance(
        remote.boundary.launch_clock.error_us, remote.project_clock.error_us
    )
    assert tolerance is not None
    actual = state.intent.expires_at - timedelta(microseconds=tolerance + (edge == "beyond_limit"))

    async def conservative(message):
        reply = await remote.send(message)
        return reply.model_copy(
            update={
                "evidence": reply.evidence.model_copy(
                    update={
                        "accepted": replace(reply.evidence.accepted, expires_at=actual),
                        "effective_expires_at": actual,
                    }
                )
            }
        )

    replace_sender(remote, conservative)
    receipt = await deliver(remote)
    assert receipt.may_have_applied and receipt.actual_expires_at == actual
    if edge == "at_limit":
        assert receipt.confirmation == "confirmed" and receipt.refusal is None
        assert not state.store.record.requires_withdrawal
    else:
        assert receipt.confirmation == "pending" and receipt.refusal == "expiry_outside_tolerance"
        assert (
            state.store.record.requires_withdrawal
            and state.store.record.pending_operation == state.intent.operation_id
        )
        assert state.store.record.last_acknowledged_version == 0
        assert not state.operations.inspect(
            authenticated(state.reviewer), state.intent.key
        ).effective


@pytest.mark.parametrize(
    "fault", ["missing", "other_operation", "overrun", "unbounded", "clock_validity"]
)
async def test_expiry_ceiling_requires_exact_retained_launch_assurance(remote, fault):
    intent = project_intent_to_wire(remote.state.intent)
    timing = remote.timings[intent]
    if fault == "missing":
        remote.timings.clear()
    elif fault == "other_operation":
        remote.timings[intent] = replace(timing, intent=replace(intent, operation_id="other"))
    elif fault == "overrun":
        remote.timings[intent] = replace(
            timing, expiry_latest_ns=(_utc_us(intent.expires_at) + 1) * 1000
        )
    elif fault == "clock_validity":
        replace_sender(
            remote,
            remote.send,
            launch_clock=replace(
                remote.boundary.launch_clock,
                valid_until_us=timing.expiry_latest_ns // 1000 - 1,
            ),
        )
    else:
        remote.timings[intent] = replace(timing, expiry_latest_ns=None)
    assert await deliver(remote) is None
    assert remote.state.store.record.pending_operation == remote.state.intent.operation_id
    assert "remote-ack" not in remote.state.store.receipts


async def test_unexpected_provider_clipping_cannot_become_original_confirmation(
    remote, monkeypatch
):
    state = remote.state
    original = state.provider.change

    def clipped(value):
        return original(replace(value, expires_at=value.expires_at - 5))

    monkeypatch.setattr(state.provider, "change", clipped)
    assert await deliver(remote) is None
    assert await state.allowed()
    assert await deliver(remote, retry=True) is None
    assert (
        state.store.record.last_acknowledged_version == 0
        and "remote-ack" not in state.store.receipts
    )
    assert state.binding.change.expires_at > state.reading[0].monotonic
    state.advance(31)
    assert not await state.allowed()


@pytest.mark.parametrize(
    "fault", ["service_scope", "target", "authentication", "tunnel", "old_capability"]
)
async def test_authentication_and_trusted_target_precede_provider_work(remote, fault):
    from starlette.datastructures import Headers

    if fault == "service_scope":
        remote.boundary = replace(
            remote.boundary, service=replace(remote.boundary.service, workspace_id=9)
        )
    elif fault == "target":
        remote.boundary = replace(
            remote.boundary,
            target=replace(
                remote.boundary.target, key=replace(remote.boundary.target.key, grant_id="other")
            ),
        )
    elif fault == "old_capability":
        remote.pod.register(capabilities=("sandbox_network_change_v1",))
    elif fault == "tunnel":
        remote.pod.registry.deregister("runner", session=remote.pod.connection)

    async def direct(message):
        return await remote.pod.receiver.receive(
            remote.scenario.context,
            Headers() if fault == "authentication" else HEADERS,
            message.model_dump_json().encode(),
        )

    replace_sender(remote, direct)
    if fault == "authentication":
        with pytest.raises(PermissionError, match="Service authentication required"):
            await deliver(remote)
    else:
        assert await deliver(remote) is None
    assert not await remote.state.allowed()
    assert remote.state.store.record.pending_operation == remote.state.intent.operation_id


async def test_actual_live_traffic_requires_retirement_and_fresh_inspection(remote, monkeypatch):
    from threading import Event

    from omnigent.inner import tcp_egress_wire
    from tests.host.test_grant_binding_operations import (
        _assert_tcp_stream_withdrawn,
        _client,
        _read_frame,
        _tcp_request,
    )

    state = remote.state
    assert (await deliver(remote)).confirmation == "confirmed"
    requester = state.store.current.requester

    async def withdraw():
        _commit_withdrawal(state, "withdrawal")
        register(remote)
        assert await deliver(remote, actor=requester, acknowledgement="withdrawal-ack") is None
        assert state.store.record.pending_operation == "withdrawal"
        inspection = await remote.operations.inspect(authenticated(requester), state.intent.key)
        assert inspection.confirmation == "pending" and not inspection.effective
        assert not inspection.revocation_complete and "withdrawal-ack" not in state.store.receipts

    if state.mode == "http":
        proxy, destination = state.owned.enforcement, state.target.destination
        async with _client(
            proxy, destination.host, destination.port, "http", state.ca_paths[2]
        ) as client:
            await client.send("/optional/hold")
            assert b"200 OK" in await asyncio.wait_for(client.reader.readuntil(b"\r\n\r\n"), 3)
            assert await asyncio.wait_for(client.reader.readexactly(1), 3) == b"a"
            handlers = tuple(proxy._client_tasks)
            await withdraw()
            assert await asyncio.wait_for(client.reader.read(), 3) == b""
            assert await asyncio.wait_for(state.origin.resets.get(), 3) == "/optional/hold"
        await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), 3)
    else:
        broker = state.owned.enforcement
        retired, release = Event(), Event()
        original_relay = broker._relay

        def relay(*args, **kwargs):
            try:
                return original_relay(*args, **kwargs)
            finally:
                retired.set()
                assert release.wait(3)

        monkeypatch.setattr(broker, "_relay", relay)
        try:
            with _tcp_request(broker, state.target.destination.name) as client:
                assert client.recv(1) == b"\x00"
                tcp_egress_wire.write_frame(client, b"I", b"local")
                assert _read_frame(client) == (b"O", b"local")
                await withdraw()
                assert retired.wait(3)
                _assert_tcp_stream_withdrawn(client)
                release.set()
                with broker._condition:
                    assert broker._condition.wait_for(
                        lambda: not broker._policy_streams, timeout=3
                    )
        finally:
            release.set()
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("retry mutated"))
    receipt = await deliver(remote, actor=requester, acknowledgement="withdrawal-ack", retry=True)
    assert receipt.confirmation == "confirmed" and receipt.status == "revoked"
    inspection = await remote.operations.inspect(authenticated(requester), state.intent.key)
    assert inspection.revocation_complete and not inspection.effective
    assert not await state.allowed()


async def test_renewal_uses_only_stored_acknowledged_version_and_frozen_projection(remote):
    state = remote.state
    assert (await deliver(remote)).confirmation == "confirmed"
    requester = state.store.current.requester
    state.advance(1)
    state.store.current = replace(
        state.store.current, provider=replace(state.store.current.provider, version=999)
    )
    renewal = replace(
        state.store.record.request,
        request_id="renewal",
        previous_request_id=state.store.record.request.request_id,
        requested_at=state.reading[0].wall,
        expires_at=state.intent.expires_at + timedelta(seconds=1),
        expected_version=state.store.record.last_acknowledged_version,
    )
    state.operations.execute(
        authenticated(requester),
        command(state.store, requester, "request", "renewal-request", renewal),
    )
    state.operations.execute(
        authenticated(state.reviewer),
        command(state.store, state.reviewer, "approve", "renewal-approval"),
    )
    intent = state.store.record.intent
    assert intent.expected_version == intent.last_acknowledged_version == 1
    register(remote)
    receipt = await deliver(remote, acknowledgement="renewal-ack")
    assert (
        receipt.confirmation == "confirmed" and state.store.record.last_acknowledged_version == 2
    )
    assert remote.calls[-1].intent == project_intent_to_wire(intent)
    assert (
        "last_acknowledged_version" not in json.loads(remote.calls[-1].model_dump_json())["intent"]
    )
    assert state.store.current.provider.version == 999


@pytest.mark.parametrize("action", ["apply", "inspect"])
@pytest.mark.parametrize("endpoint", ["earliest", "latest"])
async def test_entire_observation_interval_must_fit_whole_widened_call(remote, action, endpoint):
    state = remote.state
    if action == "inspect":
        assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is not None

    async def outside(message):
        reply = await remote.send(message)
        delta = -1 if endpoint == "earliest" else 1
        field = "observed_" + endpoint
        window_edge = _utc_us(state.reading[0].wall) + (
            -remote.project_clock.error_us
            if endpoint == "earliest"
            else remote.project_clock.error_us
        )
        return reply.model_copy(
            update={"evidence": reply.evidence.model_copy(update={field: window_edge + delta})}
        )

    replace_sender(remote, outside)
    assert await deliver(remote, retry=action == "inspect") is None
    assert (
        "remote-ack" not in state.store.receipts
        and state.store.record.pending_operation == state.intent.operation_id
    )


async def test_preflight_clipping_is_refused_before_provider_mutation(remote, monkeypatch):
    from omnigent.host.grant_binding import LaunchClock, LaunchGrantAdapter

    state = remote.state
    # The trusted provider configuration is narrower than this pinned approval.
    adapter = LaunchGrantAdapter(
        replace(state.adapter._target, max_duration=5),
        state.provider,
        LaunchClock(
            state.reading[0],
            remote.boundary.launch_clock.error_us / 1_000_000,
            160,
            project_clock_bound_us=remote.project_clock.error_us,
        ),
        lambda: state.reading[0],
    )
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("preflight mutated"))
    with pytest.raises(GrantBindingError, match="deadline_outside_tolerance"):
        adapter.bind(state.intent)
    assert not await state.allowed() and state.store.record.last_acknowledged_version == 0


async def test_clock_loss_after_unacknowledged_mutation_preserves_original_monotonic_expiry(
    remote, monkeypatch
):
    state = remote.state
    original = state.provider.change

    def lose_clock(value):
        observed = original(value)
        state.adapter._clock_failed = True
        return observed

    monkeypatch.setattr(state.provider, "change", lose_clock)
    assert await deliver(remote) is None
    assert remote.replies[-1].outcome == "unconfirmed" and await state.allowed()
    deadline = state.binding.change.expires_at
    assert state.store.record.last_acknowledged_version == 0
    requester = state.store.current.requester
    _commit_withdrawal(state, "withdrawal")
    register(remote)
    assert state.store.record.intent.expected_version == 0
    remote.scenario.launch = LaunchNetworkChangeReceiver(
        remote.owner, clock=lambda: state.reading[0].wall, clock_guarantee=None
    )
    replace_sender(remote, remote.send, launch_clock=None)
    receipt = await deliver(remote, actor=requester, acknowledgement="withdrawal-ack")
    assert receipt.confirmation == "pending" and receipt.may_have_applied
    assert (
        state.store.record.requires_withdrawal
        and state.store.record.last_acknowledged_version == 0
    )
    assert state.store.record.pending_operation == "withdrawal" and await state.allowed()
    assert state.binding.change.expires_at == deadline
    state.advance(31)
    assert not await state.allowed()
    assert (
        await remote.operations.inspect(authenticated(requester), state.intent.key)
    ).confirmation == "pending"
    assert not state.operations.inspect(
        authenticated(requester), state.intent.key
    ).revocation_complete


@pytest.mark.parametrize("clock_bounds", [(0.125, 0)], indirect=True)
async def test_host_interval_outside_project_call_window_stays_unconfirmed(remote):
    assert await deliver(remote) is None
    assert await remote.state.allowed()
    assert remote.replies[-1].outcome == "unconfirmed"
    assert remote.state.store.record.pending_operation == remote.state.intent.operation_id
    assert remote.state.store.record.last_acknowledged_version == 0
    assert "remote-ack" not in remote.state.store.receipts


async def _pending_renewal_with_lost_withdrawal(remote, *, applied, denied=False):
    state = remote.state
    assert (await deliver(remote)).confirmation == "confirmed"
    retained = state.store.record.last_acknowledged_intent
    retained_approval = state.store.record.last_acknowledged_approval
    state.advance(1)
    requester = state.store.current.requester
    renewal = replace(
        state.store.record.request,
        request_id="renewal",
        previous_request_id=state.store.record.request.request_id,
        requested_at=state.reading[0].wall,
        expires_at=state.intent.expires_at + timedelta(seconds=1),
        expected_version=state.store.record.last_acknowledged_version,
    )
    state.operations.execute(
        authenticated(requester),
        command(state.store, requester, "request", "renewal-request", renewal),
    )
    state.operations.execute(
        authenticated(state.reviewer),
        command(state.store, state.reviewer, "deny" if denied else "approve", "renewal-decision"),
    )
    pending = state.store.record.approval_intent
    if denied:
        assert pending == retained and state.store.record.pending_operation is None
    else:
        register(remote)

        async def lose_renewal(message):
            if applied:
                await remote.send(message)
            raise ConnectionError("renewal reply unavailable")

        replace_sender(remote, lose_renewal)
        assert await deliver(remote, acknowledgement="renewal-ack") is None
        replace_sender(remote, remote.send)
    withdrawal = _commit_withdrawal(state, "withdrawal")
    register(remote)
    assert withdrawal.request_id == retained.request_id

    async def lose_withdrawal(message):
        raise ConnectionError("withdrawal delivery unavailable")

    replace_sender(remote, lose_withdrawal)
    assert await deliver(remote, actor=requester, acknowledgement="withdrawal-ack") is None
    replace_sender(remote, remote.send)
    assert state.store.record.last_acknowledged_intent == retained
    assert state.store.record.last_acknowledged_approval == retained_approval
    assert state.store.record.approval_intent == pending
    assert state.store.record.last_acknowledged_version == 1
    proven = pending if applied else retained
    correction = replace(
        command(state.store, requester, "recover_revoke", "correction"),
        expected_pending_operation=withdrawal.operation_id,
        expected_provider_version=proven.expected_version + 1,
    )
    return requester, correction, proven


@pytest.mark.parametrize(
    "applied,denied",
    [
        pytest.param(False, False, id="unapplied-renewal"),
        pytest.param(True, False, id="lost-renewal-reply"),
        pytest.param(False, True, id="denied-renewal"),
    ],
)
async def test_portable_renewal_recovery_preserves_exact_proven_approval(
    remote, monkeypatch, applied, denied
):
    state = remote.state
    requester, correction, proven = await _pending_renewal_with_lost_withdrawal(
        remote, applied=applied, denied=denied
    )
    before = state.store.record
    deadlines = {
        operation: binding.change.expires_at
        for operation, binding in remote.owner.bindings.items()
    }
    calls, lookups, commits = len(remote.calls), len(state.store.lookups), state.store.commit_calls
    receipt = await remote.operations.recover_revoke(authenticated(requester), correction)
    assert receipt is not None and receipt.confirmation == "pending"
    assert len(remote.calls) == calls + 1 and remote.calls[-1].action == "inspect"
    assert remote.calls[-1].intent == project_intent_to_wire(proven)
    assert len(state.store.lookups) == lookups + 2 and state.store.commit_calls == commits + 1
    assert state.store.record.intent.request_id == proven.request_id
    assert state.store.record.intent.expected_version == proven.expected_version + 1
    assert state.store.record.last_acknowledged_intent == before.last_acknowledged_intent
    assert state.store.record.last_acknowledged_approval == before.last_acknowledged_approval
    assert state.store.record.last_acknowledged_version == before.last_acknowledged_version
    assert state.store.record.approval_intent == before.approval_intent
    assert state.store.record.first_requested_at == before.first_requested_at
    assert state.store.record.request_ids == before.request_ids
    assert not state.operations.inspect(authenticated(requester), state.intent.key).effective
    register(remote)

    async def lose_applied_withdrawal(message):
        await remote.send(message)
        raise ConnectionError("applied withdrawal reply lost")

    replace_sender(remote, lose_applied_withdrawal)
    assert await deliver(remote, actor=requester, acknowledgement="correction-ack") is None
    assert not await state.allowed()
    assert state.store.record.pending_operation == correction.operation_id
    assert state.store.record.last_acknowledged_version == before.last_acknowledged_version
    assert "correction-ack" not in state.store.receipts
    replace_sender(remote, remote.send)
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("retry mutated"))
    inspections = _count_inspections(monkeypatch, state.provider)
    closed = await deliver(remote, actor=requester, acknowledgement="correction-ack", retry=True)
    assert closed.confirmation == "confirmed" and closed.status == "revoked"
    assert len(inspections) == 1
    assert state.store.record.pending_operation is None
    assert state.store.record.last_acknowledged_version == proven.expected_version + 2
    assert state.store.record.last_acknowledged_intent == before.last_acknowledged_intent
    assert state.store.record.last_acknowledged_approval == before.last_acknowledged_approval
    assert state.store.record.approval_intent == before.approval_intent
    assert {
        operation: remote.owner.bindings[operation].change.expires_at for operation in deadlines
    } == deadlines
    calls, commits = len(remote.calls), state.store.commit_calls
    assert await remote.operations.recover_revoke(authenticated(requester), correction) == receipt
    assert (
        await deliver(
            remote,
            actor=requester,
            operation=correction.operation_id,
            acknowledgement="correction-ack",
            retry=True,
        )
        == closed
    )
    assert len(remote.calls) == calls and state.store.commit_calls == commits
    assert not await state.allowed()


@pytest.mark.parametrize("clock_bounds", [(0, 0)], indirect=True)
@pytest.mark.parametrize("applied", [False, True], ids=["unapplied-renewal", "lost-renewal-reply"])
@pytest.mark.parametrize(
    "fault",
    [
        "intent",
        "attempt",
        "conditional_attempt",
        "version",
        "revision",
        "pending",
        "authority",
        "clock",
        "retained_intent",
        "retained_approval",
    ],
)
async def test_portable_renewal_recovery_refuses_stale_or_mismatched_proof(
    remote, monkeypatch, applied, fault
):
    state = remote.state
    requester, correction, proven = await _pending_renewal_with_lost_withdrawal(
        remote, applied=applied
    )
    before = state.store.record
    receipts = dict(state.store.receipts)
    commits = state.store.commit_calls
    calls = len(remote.calls)
    after_dispatch = []
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("proof mutated"))

    async def mismatched(message):
        reply = await remote.send(message)
        assert reply.outcome == "observed" and reply.request == message
        assert message.intent == project_intent_to_wire(proven)
        if fault == "intent":
            reply = reply.model_copy(
                update={
                    "evidence": reply.evidence.model_copy(
                        update={
                            "accepted": replace(
                                reply.evidence.accepted, request_id="unrelated-request"
                            ),
                        }
                    )
                }
            )
        elif fault == "attempt":
            current = remote.operations._attempt
            remote.operations._attempt = replace(
                current,
                request=message.model_copy(update={"attempt_id": "newer-recorded-attempt"}),
            )
        elif fault == "conditional_attempt":
            lookup = state.store.lookup

            def supersede(key, actor, operation_id):
                remote.operations._attempt = None
                return lookup(key, actor, operation_id)

            monkeypatch.setattr(state.store, "lookup", supersede)
        elif fault == "version":
            reply = reply.model_copy(
                update={
                    "evidence": reply.evidence.model_copy(
                        update={
                            "resulting_version": reply.evidence.resulting_version + 1,
                        }
                    )
                }
            )
        elif fault == "revision":
            state.store.record = replace(state.store.record, revision=before.revision + 1)
        elif fault == "pending":
            state.store.record = replace(state.store.record, pending_operation="new-withdrawal")
        elif fault == "authority":
            state.store.actors[requester.key] = replace(
                requester, caller=replace(requester.caller, level=LEVEL_READ)
            )
        elif fault == "retained_intent":
            state.store.record = replace(
                state.store.record,
                last_acknowledged_intent=replace(
                    before.last_acknowledged_intent, operation_id="other-approval"
                ),
            )
        elif fault == "retained_approval":
            state.store.record = replace(
                state.store.record,
                last_acknowledged_approval=replace(
                    before.last_acknowledged_approval,
                    request=replace(before.last_acknowledged_approval.request, request_id="other"),
                ),
            )
        else:
            state.store.project_clock_bound_us += 1
        after_dispatch.append(state.store.record)
        return reply

    replace_sender(remote, mismatched)
    if fault in ("intent", "attempt", "version"):
        assert await remote.operations.recover_revoke(authenticated(requester), correction) is None
    else:
        with pytest.raises(
            GrantOperationError,
            match=(
                r"stale_revision|stale_recovery|stale_attempt|"
                r"unauthorized|project_clock_bound_unavailable"
            ),
        ):
            await remote.operations.recover_revoke(authenticated(requester), correction)
    assert len(remote.calls) == calls + 1
    assert state.store.receipts == receipts and state.store.commit_calls == commits
    assert state.store.record.pending_operation is not None
    assert state.store.record.last_acknowledged_version == before.last_acknowledged_version
    assert state.store.record == after_dispatch[0]
    if fault == "authority":
        state.store.actors[requester.key] = requester
    assert not state.operations.inspect(authenticated(requester), state.intent.key).effective


@pytest.mark.parametrize("clock_bounds", [(0, 0)], indirect=True)
async def test_portable_recovery_refuses_missing_retained_approval_metadata(remote):
    state = remote.state
    assert (await deliver(remote)).confirmation == "confirmed"
    requester = state.store.current.requester
    withdrawal = _commit_withdrawal(state, "withdrawal")
    state.store.record = replace(state.store.record, last_acknowledged_approval=None)
    correction = replace(
        command(state.store, requester, "recover_revoke", "correction"),
        expected_pending_operation=withdrawal.operation_id,
        expected_provider_version=state.store.record.last_acknowledged_version,
    )
    before = state.store.record, len(remote.calls), state.store.commit_calls
    with pytest.raises(GrantOperationError, match="unverified_recovery"):
        await remote.operations.recover_revoke(authenticated(requester), correction)
    assert (state.store.record, len(remote.calls), state.store.commit_calls) == before
    assert state.store.record.pending_operation == withdrawal.operation_id


async def test_portable_recovery_refuses_nonrequester_session(remote):
    state = remote.state
    withdrawal = _commit_withdrawal(state, "withdrawal")
    reviewer = state.reviewer
    correction = replace(
        command(state.store, reviewer, "recover_revoke", "correction"),
        expected_pending_operation=withdrawal.operation_id,
        expected_provider_version=1,
    )
    before = state.store.record, dict(state.store.receipts), list(state.store.audit)
    calls, commits = len(remote.calls), state.store.commit_calls
    lookups = len(state.store.lookups)
    with pytest.raises(GrantOperationError, match=r"^cannot_revoke$"):
        await remote.operations.recover_revoke(authenticated(reviewer), correction)
    assert (state.store.record, state.store.receipts, state.store.audit) == before
    assert len(remote.calls) == calls and state.store.commit_calls == commits
    assert len(state.store.lookups) == lookups + 1


@pytest.mark.parametrize("clock_bounds", [(0, 0)], indirect=True)
@pytest.mark.parametrize("applied", [False, True], ids=["unapplied-renewal", "lost-renewal-reply"])
async def test_authorized_recovery_version_alone_cannot_prove_other_approval(remote, applied):
    state = remote.state
    requester, correction, proven = await _pending_renewal_with_lost_withdrawal(
        remote, applied=applied
    )
    other = (
        state.store.record.last_acknowledged_intent
        if applied
        else state.store.record.approval_intent
    )
    assert other != proven
    correction = replace(correction, expected_provider_version=other.expected_version + 1)
    before = state.store.record, dict(state.store.receipts), state.store.commit_calls
    calls = len(remote.calls)
    assert await remote.operations.recover_revoke(authenticated(requester), correction) is None
    assert len(remote.calls) == calls + 1 and remote.calls[-1].action == "inspect"
    assert remote.calls[-1].intent == project_intent_to_wire(other)
    assert (state.store.record, state.store.receipts, state.store.commit_calls) == before
    assert not state.operations.inspect(authenticated(requester), state.intent.key).effective
