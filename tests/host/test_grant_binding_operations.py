"""Committed project intents against the real local provider and socket fixtures."""

import asyncio
import math
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from omnigent.host.grant_binding import (
    ClockReading,
    GrantBindingError,
    LaunchClock,
    LaunchGrantAdapter,
    LocalGrantTarget,
)
from omnigent.host.local_network_control import LocalNetworkControlProvider
from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlCapabilities,
    NetworkControlLaunch,
    NetworkGrantChange,
    change_confirmed,
)
from omnigent.inner import tcp_egress_wire
from omnigent.inner.egress.grants import SandboxNetworkGrants
from omnigent.inner.egress.rules import parse_rules
from omnigent.inner.tcp_egress import TcpEgressBroker
from omnigent.planes.grant_decisions import HttpCapability, LaunchIdentity, NamedTcpCapability
from omnigent.planes.grant_operations import (
    GrantDestination,
    GrantKey,
    GrantOperationError,
    GrantOperations,
    TrustedGrantConfirmation,
)
from omnigent.server.auth import LEVEL_READ
from tests.inner.egress.conftest import ca_paths as ca_paths
from tests.inner.egress.test_proxy_grants import _client, _local_origin, _proxy
from tests.inner.egress.test_proxy_grants import local_destination as local_destination
from tests.inner.sandbox.test_tcp_egress import (
    _assert_tcp_stream_withdrawn,
    _read_frame,
    _tcp_request,
)
from tests.inner.sandbox.test_tcp_egress import broker_dir as broker_dir
from tests.inner.sandbox.test_tcp_egress import echo_server as echo_server
from tests.inner.sandbox.test_tcp_egress import tcp_route as tcp_route
from tests.planes.test_grant_decisions import capability as capability
from tests.planes.test_grant_decisions import current as current
from tests.planes.test_grant_decisions import grant_request as grant_request
from tests.planes.test_grant_operations import (
    MemoryGrantStore,
    authenticated,
    command,
    request_and_approve,
)


@pytest.fixture
def provider_limit():
    return 60


@pytest.fixture
def host_skew(provider_limit):
    return 0.125 if provider_limit < 30 else 0


@pytest.fixture
def project_bound(provider_limit):
    return 125_000 if provider_limit < 30 else 0


@pytest.fixture
def monotonic_anchor():
    return 100.0


@pytest.fixture
def grant_duration():
    return 30


@pytest.fixture(params=["http", "named-tcp"])
async def real_launch(
    request,
    current,
    grant_request,
    ca_paths,
    local_destination,
    broker_dir,
    provider_limit,
    host_skew,
    project_bound,
    monotonic_anchor,
    grant_duration,
):
    mode = request.param
    reading = [ClockReading(current.now, monotonic_anchor)]
    async with AsyncExitStack() as stack:
        origin = None
        if mode == "http":
            origin = await stack.enter_async_context(_local_origin(ca_paths, "http"))
            destination = HttpNetworkDestination("api.example.test", origin.port)
            capability = HttpCapability(
                tuple(parse_rules([f"GET {destination.host}:{destination.port}/optional/**"]))
            )
        else:
            destination = request.getfixturevalue("tcp_route")
            capability = NamedTcpCapability(destination)

        async def create(name):
            grants = SandboxNetworkGrants(
                {(destination.host, destination.port)},
                max_duration=provider_limit,
                clock=lambda: reading[0].monotonic,
            )
            if mode == "http":
                enforcement = await _proxy(
                    stack, ca_paths, destination.host, destination.port, grants
                )
            else:
                enforcement = TcpEgressBroker(
                    [destination], broker_dir / f"{name}.sock", network_grants=grants
                )
                stack.callback(enforcement.stop)
            return SimpleNamespace(grants=grants, enforcement=enforcement)

        owned = await create("original")
        launch = NetworkControlLaunch("host", current.accountable_role.active_session_id, "runner")
        provider = LocalNetworkControlProvider(clock=lambda: reading[0].monotonic)
        provider.bind(launch, **{mode.replace("-", "_"): owned.enforcement})
        target = GrantDestination(
            LaunchIdentity("sandbox-launch", "generation-1"), launch, destination, capability
        )
        key = GrantKey(0, current.project.id, "grant")
        local = LocalGrantTarget(
            key,
            target,
            "sandbox",
            owned.grants.inspect(destination.host, destination.port).generation,
            provider_limit,
        )
        correlation = LaunchClock(
            reading[0],
            host_skew,
            160.0,
            project_clock_bound_us=project_bound,
        )
        adapter = LaunchGrantAdapter(local, provider, correlation, lambda: reading[0])
        context = replace(
            current,
            provider=replace(
                current.provider,
                launch=target.launch,
                capability=capability,
                version=0,
                http_supported=mode == "http",
                tcp_names=frozenset({destination.name}) if mode != "http" else frozenset(),
            ),
            limits=replace(
                current.limits,
                http_rules=capability.rules if mode == "http" else (),
                tcp_routes=(destination,) if mode != "http" else (),
            ),
        )
        grant_request = replace(
            grant_request,
            launch=target.launch,
            capability=capability,
            expected_version=0,
            expires_at=current.now + timedelta(seconds=grant_duration),
        )

        class ProjectClockGrantStore(MemoryGrantStore):
            def lookup(self, key, actor, operation_id):
                # Project time is explicit; provider versions come only from receipts.
                self.current = replace(
                    self.current,
                    now=reading[0].wall,
                )
                return super().lookup(key, actor, operation_id)

        store = ProjectClockGrantStore(context, target, (context.requester, *context.reviewers))
        store.project_clock_bound_us = correlation.project_clock_bound_us
        operations = GrantOperations(store)
        reviewer, approval, _ = request_and_approve((store, operations, grant_request, None, None))
        intent = store.record.intent
        binding = adapter.bind(intent)

        def apply_pending(
            operation=approval.operation_id, acknowledgement="ack", bound=binding, *, retry=False
        ):
            return operations.apply_pending(
                authenticated(reviewer),
                key,
                operation,
                acknowledgement,
                bound,
                adapter,
                retry=retry,
            )

        def advance(seconds):
            reading[0] = ClockReading(
                reading[0].wall + timedelta(seconds=seconds), reading[0].monotonic + seconds
            )

        async def allowed(enforcement=owned.enforcement, path="/optional/ok"):
            if mode == "http":
                async with _client(
                    enforcement, destination.host, destination.port, "http", ca_paths[2]
                ) as client:
                    return await client.result(await client.send(path)) == 200
            with _tcp_request(enforcement, destination.name) as client:
                return client.recv(1) == b"\x00"

        yield SimpleNamespace(
            mode=mode,
            owned=owned,
            provider=provider,
            target=target,
            adapter=adapter,
            store=store,
            operations=operations,
            reviewer=reviewer,
            intent=intent,
            binding=binding,
            apply=apply_pending,
            advance=advance,
            allowed=allowed,
            create=create,
            reading=reading,
            origin=origin,
            ca_paths=ca_paths,
        )
        provider.close()


async def test_local_withdrawal_fences_delayed_first_apply_and_renewal(real_launch):
    state = real_launch
    provider, grants = state.provider, state.owned.grants
    destination = state.target.destination
    remaining = "independent" if state.mode == "http" else "none"
    before = len(state.store.lookups), state.store.commit_calls
    initial = provider.inspect(state.target.host_launch, destination)
    assert initial.grant.version == 0 and initial.remaining_access == remaining
    approval = NetworkGrantChange(
        state.target.host_launch,
        destination,
        initial.grant.generation,
        0,
        state.reading[0].monotonic + 30,
    )
    withdrawal = replace(approval, expires_at=None)
    observed = provider.change(withdrawal)
    assert change_confirmed(withdrawal, observed)
    withdrawn = grants.inspect(destination.host, destination.port)
    assert withdrawn.version == 1 and not withdrawn.allowed_at_inspection
    late = provider.change(approval)
    assert not change_confirmed(approval, late)
    assert late.grant == withdrawn and late.last_change == withdrawal
    assert late.remaining_access == remaining and not grants.allows(
        destination.host, destination.port
    )
    assert not await state.allowed()

    fresh = replace(approval, expected_version=1)
    acknowledged = provider.change(fresh)
    assert change_confirmed(fresh, acknowledged) and acknowledged.grant.version == 2
    assert grants.allows(destination.host, destination.port)
    renewal = replace(fresh, expected_version=2, expires_at=fresh.expires_at + 1)
    withdrawal = replace(renewal, expires_at=None)
    observed = provider.change(withdrawal)
    assert change_confirmed(withdrawal, observed)
    withdrawn = grants.inspect(destination.host, destination.port)
    assert withdrawn.version == 3 and not withdrawn.allowed_at_inspection
    late = provider.change(renewal)
    assert not change_confirmed(renewal, late)
    assert late.grant == withdrawn and late.last_change == withdrawal
    assert late.remaining_access == remaining and not grants.allows(
        destination.host, destination.port
    )
    assert not await state.allowed()
    assert (len(state.store.lookups), state.store.commit_calls) == before


def _count_inspections(monkeypatch, provider):
    inspections = []
    original = provider._inspect

    def counted(*args):
        inspections.append(args)
        return original(*args)

    monkeypatch.setattr(provider, "_inspect", counted)
    return inspections


async def test_duplicate_delivery_to_one_live_owner_never_mutates_twice(real_launch, monkeypatch):
    state = real_launch
    inspections = _count_inspections(monkeypatch, state.provider)
    state.advance(10)
    assert state.apply().status == "approved"
    assert len(inspections) == 1
    assert await state.allowed()
    destination = state.target.destination
    deadline = state.owned.grants.inspect(destination.host, destination.port).expires_at
    assert deadline == state.binding.change.expires_at
    monkeypatch.setattr(
        state.owned.grants, "grant", lambda *args, **kwargs: pytest.fail("duplicate mutation")
    )
    inspections.clear()
    state.advance(5)
    observed = state.adapter.apply_sandbox_network_change(state.intent, state.binding)
    assert observed.grant.version == 1 and observed.grant.expires_at == deadline
    assert deadline - state.reading[0].monotonic <= 15
    assert len(inspections) == 1
    with pytest.raises(GrantBindingError, match="conflicting_command"):
        state.adapter.bind(
            replace(state.intent, expires_at=state.intent.expires_at + timedelta(seconds=1))
        )
    inspections.clear()
    assert state.apply().status == "approved"
    assert not inspections
    state.advance(15)
    with pytest.raises(GrantBindingError, match="expired_grant"):
        state.adapter.apply_sandbox_network_change(state.intent, state.binding)
    assert not await state.allowed()


@pytest.mark.parametrize("difference", ["expiration", "operation"])
async def test_notification_retry_requires_the_entire_provider_command(
    real_launch, monkeypatch, difference
):
    state = real_launch
    grants = state.owned.grants
    original = state.binding.change
    writes, notifications = [], []
    grant, revoke, notify = grants.grant, grants.revoke, grants._on_change

    def counted_grant(*args, **kwargs):
        writes.append("grant")
        return grant(*args, **kwargs)

    def counted_revoke(*args, **kwargs):
        writes.append("revoke")
        return revoke(*args, **kwargs)

    def failed_notification():
        notify()
        notifications.append("failed")
        raise RuntimeError("notification response lost")

    def delivered_notification():
        notifications.append("delivered")
        notify()

    with monkeypatch.context() as patch:
        patch.setattr(grants, "grant", counted_grant)
        patch.setattr(grants, "revoke", counted_revoke)
        patch.setattr(grants, "_on_change", failed_notification)
        result = (
            await asyncio.to_thread(state.apply) if state.mode == "named-tcp" else state.apply()
        )
        assert result is None
        applied = grants.inspect(state.target.destination.host, state.target.destination.port)
        assert applied.version == 1 and applied.expires_at == original.expires_at
        assert state.store.record.last_acknowledged_version == 0
        assert await state.allowed()
        candidate = replace(
            original, expires_at=original.expires_at - 1 if difference == "expiration" else None
        )
        result = (
            await asyncio.to_thread(state.provider.change, candidate)
            if state.mode == "named-tcp"
            else state.provider.change(candidate)
        )
        assert result is None
        assert notifications == ["failed", "failed"]
        assert writes == ["grant", "grant" if difference == "expiration" else "revoke"]
        assert (
            grants.inspect(state.target.destination.host, state.target.destination.port) == applied
        )
        inspections = _count_inspections(patch, state.provider)
        # The adapter retries by inspection; it cannot resend even an exact mutation.
        assert state.apply(retry=True) is None
        assert notifications == ["failed", "failed"] and len(writes) == 2
        assert len(inspections) == 1
        inspections.clear()
        patch.setattr(grants, "_on_change", delivered_notification)
        observed = (
            await asyncio.to_thread(state.provider.change, original)
            if state.mode == "named-tcp"
            else state.provider.change(original)
        )
        assert change_confirmed(original, observed) and not change_confirmed(candidate, observed)
        assert notifications == ["failed", "failed", "delivered"] and len(writes) == 2
        assert observed.last_change == original and observed.grant == applied
        assert state.store.record.last_acknowledged_version == 0
        assert len(inspections) == 1
        inspections.clear()
        assert state.apply(retry=True).confirmation == "confirmed"
        assert state.store.record.last_acknowledged_version == 1
        assert len(inspections) == 1
        assert len(writes) == 2 and len(notifications) == 3
        assert state.binding.change.expires_at == original.expires_at


async def test_failed_candidate_claim_preserves_both_owners_until_explicit_retirement(real_launch):
    state = real_launch
    applied = await asyncio.to_thread(state.apply) if state.mode == "named-tcp" else state.apply()
    assert applied.confirmation == "confirmed"
    candidate = await state.create("candidate")
    candidate_launch = replace(state.target.host_launch, session_id="candidate-session")
    candidate_owner = LocalNetworkControlProvider(clock=lambda: state.reading[0].monotonic)
    enforcement = {state.mode.replace("-", "_"): candidate.enforcement}
    destination = state.target.destination
    original = state.owned.grants.inspect(destination.host, destination.port)
    try:
        if state.mode == "named-tcp":
            await asyncio.to_thread(candidate_owner.bind, candidate_launch, **enforcement)
        else:
            candidate_owner.bind(candidate_launch, **enforcement)
        before = candidate_owner.inspect(candidate_launch, destination)
        with pytest.raises(ValueError, match="already controlled"):
            if state.mode == "named-tcp":
                await asyncio.to_thread(state.provider.bind, candidate_launch, **enforcement)
            else:
                state.provider.bind(candidate_launch, **enforcement)
        assert state.owned.grants.inspect(destination.host, destination.port) == original
        assert candidate_owner.inspect(candidate_launch, destination).grant == before.grant
        expected = NetworkControlCapabilities(
            http=state.mode == "http", named_tcp=state.mode == "named-tcp"
        )
        assert candidate_owner.capabilities(candidate_launch) == expected
        assert state.provider.capabilities(state.target.host_launch) == expected
        assert state.provider.inspect(candidate_launch, destination) is None
        assert candidate_owner.inspect(state.target.host_launch, destination) is None
        assert await state.allowed() and not await state.allowed(candidate.enforcement)
        state.adapter.retire()
        assert state.owned.grants.allows(destination.host, destination.port)
        # Retirement is the owner's decision, independent of claiming the candidate.
        if state.mode == "named-tcp":
            await asyncio.to_thread(state.provider.close)
        else:
            state.provider.close()
        assert state.owned.grants.inspect(destination.host, destination.port).closed
        assert (
            state.provider.capabilities(state.target.host_launch) == NetworkControlCapabilities()
        )
        assert candidate_owner.inspect(candidate_launch, destination).grant == before.grant
        with pytest.raises(GrantBindingError, match="retired_binding"):
            state.adapter.bind(state.intent)
        assert not await state.allowed()
    finally:
        if state.mode == "named-tcp":
            await asyncio.to_thread(candidate_owner.close)
        else:
            candidate_owner.close()


@pytest.mark.parametrize("same_deadline", [False, True], ids=["different-command", "same-command"])
async def test_competing_grant_identity_does_not_create_an_independent_provider_lease(
    real_launch, monkeypatch, same_deadline
):
    state = real_launch
    applied = await asyncio.to_thread(state.apply) if state.mode == "named-tcp" else state.apply()
    assert applied.confirmation == "confirmed"
    destination = state.target.destination
    before = state.owned.grants.inspect(destination.host, destination.port)
    competitor_intent = replace(
        state.intent,
        key=replace(state.intent.key, grant_id="competing-grant"),
        operation_id="competing-approval",
        request_id="competing-request",
        expires_at=state.intent.expires_at - timedelta(seconds=0 if same_deadline else 1),
    )
    competitor = LaunchGrantAdapter(
        LocalGrantTarget(competitor_intent.key, state.target, "sandbox", before.generation, 60),
        state.provider,
        LaunchClock(state.reading[0], 0, 160, project_clock_bound_us=0),
        lambda: state.reading[0],
    )
    binding = competitor.bind(competitor_intent)
    assert competitor_intent.key != state.intent.key
    assert (binding.change == state.binding.change) is same_deadline
    writes = []
    grant = state.owned.grants.grant

    def counted(*args, **kwargs):
        writes.append(kwargs)
        return grant(*args, **kwargs)

    monkeypatch.setattr(state.owned.grants, "grant", counted)
    observed = (
        await asyncio.to_thread(
            competitor.apply_sandbox_network_change, competitor_intent, binding
        )
        if state.mode == "named-tcp"
        else competitor.apply_sandbox_network_change(competitor_intent, binding)
    )
    assert (observed is not None) is same_deadline
    assert len(writes) == (0 if same_deadline else 1)
    assert state.owned.grants.inspect(destination.host, destination.port) == before
    withdrawal = _commit_withdrawal(state, "withdraw-shared-destination")
    closed = (
        await asyncio.to_thread(_deliver_withdrawal, state, withdrawal)
        if state.mode == "named-tcp"
        else _deliver_withdrawal(state, withdrawal)
    )
    assert closed.confirmation == "confirmed"
    assert not await state.allowed()
    assert competitor.inspect_sandbox_network_change(competitor_intent, binding).grant.version == 2
    assert competitor.apply_sandbox_network_change(competitor_intent, binding) is None
    assert state.binding.change.expires_at == before.expires_at
    competitor.retire()


@pytest.mark.parametrize("finish", ["withdraw", "expiry"])
async def test_denied_renewal_preserves_real_original_deadline_and_withdrawal(
    real_launch, monkeypatch, finish
):
    state = real_launch
    applied = await asyncio.to_thread(state.apply) if state.mode == "named-tcp" else state.apply()
    assert applied.confirmation == "confirmed"
    original = state.store.record
    deadline = state.binding.change.expires_at
    state.advance(1)
    requester = state.store.current.requester
    renewal = replace(
        original.request,
        request_id="renewal",
        previous_request_id=original.request.request_id,
        requested_at=state.reading[0].wall,
        expires_at=original.request.expires_at + timedelta(seconds=1),
        expected_version=original.last_acknowledged_version,
    )
    monkeypatch.setattr(
        state.owned.grants, "grant", lambda *args, **kwargs: pytest.fail("denial renewed access")
    )
    state.operations.execute(
        authenticated(requester),
        command(state.store, requester, "request", "renew-request", renewal),
    )
    denial = command(state.store, state.reviewer, "deny", "renew-denial")
    assert state.operations.execute(authenticated(state.reviewer), denial).status == "approved"
    assert state.store.record.request == original.request
    assert state.store.record.intent == state.store.record.approval_intent == state.intent
    assert state.store.record.actual_expires_at == original.actual_expires_at
    assert state.store.record.last_acknowledged_version == 1
    observed = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert observed.grant.version == 1 and observed.grant.expires_at == deadline
    assert state.operations.inspect(
        authenticated(state.reviewer), state.intent.key, state.binding, observed
    ).effective
    if finish == "withdraw":
        withdrawal = _commit_withdrawal(state, "withdraw-original")
        assert withdrawal.request_id == original.request.request_id
        assert withdrawal.expected_version == 1
        receipt = (
            await asyncio.to_thread(_deliver_withdrawal, state, withdrawal)
            if state.mode == "named-tcp"
            else _deliver_withdrawal(state, withdrawal)
        )
        assert receipt.confirmation == "confirmed"
    else:
        state.advance(deadline - state.reading[0].monotonic)
        expired = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
        assert expired.grant.version == 2 and expired.grant.expires_at is None
        assert not state.operations.inspect(
            authenticated(state.reviewer), state.intent.key, state.binding, expired
        ).effective
    assert not await state.allowed()
    assert state.binding.change.expires_at == deadline


@pytest.mark.parametrize("provider_limit", [29.75, 60], ids=["capped", "aligned"])
async def test_lost_application_reply_requires_one_authorized_explicit_inspection(
    real_launch, monkeypatch
):
    state = real_launch
    inspections = _count_inspections(monkeypatch, state.provider)
    explicit_reads = []
    inspect = state.provider.inspect

    def inspect_once(*args):
        explicit_reads.append(args)
        return inspect(*args)

    monkeypatch.setattr(state.provider, "inspect", inspect_once)
    original = state.provider.change
    changes = []

    def lose_reply(change):
        changes.append(change)
        assert original(change) is not None
        return

    monkeypatch.setattr(state.provider, "change", lose_reply)
    assert state.apply() is None
    assert len(inspections) == 1 and len(changes) == 1
    assert not explicit_reads
    assert state.store.record.pending_operation == state.intent.operation_id
    assert await state.allowed()
    monkeypatch.setattr(
        state.owned.grants, "grant", lambda *args, **kwargs: pytest.fail("retry mutation")
    )
    inspections.clear()
    state.store.actors[state.reviewer.key] = replace(
        state.reviewer, caller=replace(state.reviewer.caller, level=LEVEL_READ)
    )
    with pytest.raises(GrantOperationError, match="unauthorized"):
        state.apply()
    assert not inspections
    assert not explicit_reads
    state.store.actors[state.reviewer.key] = state.reviewer
    state.advance(5)
    deadline = state.binding.change.expires_at
    receipt = state.apply(retry=True)
    assert receipt.status == "approved" and receipt.confirmation == "confirmed"
    assert receipt.actual_expires_at <= state.intent.expires_at
    if state.binding.host_clock_bound_us:
        assert receipt.actual_expires_at < state.intent.expires_at
    assert state.store.record.actual_expires_at == receipt.actual_expires_at
    assert state.store.record.last_acknowledged_version == 1
    assert state.store.current.provider.version == 0
    assert state.binding.change.expires_at == deadline
    assert len(inspections) == 1 and len(changes) == 1
    assert len(explicit_reads) == 1
    assert state.store.record.pending_operation is None
    assert len(state.store.audit) == 3
    state.advance(25)
    assert not await state.allowed()
    with pytest.raises(GrantBindingError, match="expired_grant"):
        state.adapter.apply_sandbox_network_change(state.intent, state.binding)


async def test_misdirection_isolation_and_replacement_use_real_generations(
    real_launch, monkeypatch
):
    state = real_launch
    other = await state.create("other")
    other_launch = replace(state.target.host_launch, session_id="other-session")
    other_target = replace(
        state.target,
        host_launch=other_launch,
        launch=LaunchIdentity("other-launch", "generation-2"),
    )
    other_provider = LocalNetworkControlProvider(clock=lambda: state.reading[0].monotonic)
    other_provider.bind(other_launch, **{state.mode.replace("-", "_"): other.enforcement})
    destination = state.target.destination
    local = LocalGrantTarget(
        state.intent.key,
        other_target,
        "other-sandbox",
        other.grants.inspect(destination.host, destination.port).generation,
        60,
    )
    other_adapter = LaunchGrantAdapter(
        local,
        other_provider,
        LaunchClock(state.reading[0], 0.25, 160, project_clock_bound_us=0),
        lambda: state.reading[0],
    )
    inspections = _count_inspections(monkeypatch, other_provider)
    try:
        with pytest.raises(GrantBindingError, match="target_mismatch"):
            other_adapter.apply_sandbox_network_change(state.intent, state.binding)
        with pytest.raises(GrantBindingError, match="unverified_binding"):
            other_adapter.inspect_sandbox_network_change(state.intent, state.binding)
        assert not inspections
        assert state.apply().status == "approved"
        assert await state.allowed()
        assert not await state.allowed(other.enforcement)
        assert other.grants.inspect(destination.host, destination.port).version == 0
        replacement = await state.create("replacement")
        state.provider.bind(
            state.target.host_launch, **{state.mode.replace("-", "_"): replacement.enforcement}
        )
        assert state.owned.grants.inspect(destination.host, destination.port).closed
        assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is None
        with pytest.raises(GrantBindingError, match="retired_binding"):
            state.adapter.bind(state.intent)
        assert replacement.grants.inspect(destination.host, destination.port).version == 0
        assert not await state.allowed(replacement.enforcement)
        assert not await state.allowed(other.enforcement)
    finally:
        other_adapter.retire()
        other_provider.close()


async def test_real_traffic_must_retire_before_project_revocation_ack(real_launch, monkeypatch):
    state = real_launch
    stale = _commit_withdrawal(state, "stale-withdrawal")
    state.adapter.apply_sandbox_network_change(state.intent, state.binding)
    assert _deliver_withdrawal(state, stale) is None
    observed = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    correction, proof = _recovery_command(state, observed)
    requester = state.store.current.requester
    state.operations.execute(authenticated(requester), correction, recovery=proof)
    intent = state.store.record.intent
    binding = state.adapter.bind(intent)

    # The receipt actor must deliver the same committed revoke operation.
    def apply_revoke(*, retry=False):
        return state.operations.apply_pending(
            authenticated(requester),
            state.intent.key,
            intent.operation_id,
            intent.operation_id + "-ack",
            binding,
            state.adapter,
            retry=retry,
        )

    def assert_pending():
        observed = state.adapter.inspect_sandbox_network_change(intent, binding)
        result = state.operations.inspect(
            authenticated(requester), state.intent.key, binding, observed
        )
        assert result.confirmation in ("pending", "unknown")
        assert result.pending_operation == intent.operation_id
        assert not result.revocation_complete and not result.effective

    if state.mode == "http":
        proxy = state.owned.enforcement
        destination = state.target.destination
        async with _client(
            proxy, destination.host, destination.port, "http", state.ca_paths[2]
        ) as client:
            await client.send("/optional/hold")
            assert b"200 OK" in await asyncio.wait_for(client.reader.readuntil(b"\r\n\r\n"), 3)
            assert await asyncio.wait_for(client.reader.readexactly(1), 3) == b"a"
            handlers = tuple(proxy._client_tasks)
            assert apply_revoke() is None
            assert_pending()
            assert await asyncio.wait_for(client.reader.read(), 3) == b""
            assert await asyncio.wait_for(state.origin.resets.get(), 3) == "/optional/hold"
        await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), 3)
    else:
        broker = state.owned.enforcement
        retired, release = threading.Event(), threading.Event()
        original_relay = broker._relay

        def relay(*args, **kwargs):
            try:
                return original_relay(*args, **kwargs)
            finally:
                retired.set()
                assert release.wait(3), "test did not release draining handler"

        monkeypatch.setattr(broker, "_relay", relay)
        try:
            with _tcp_request(broker, state.target.destination.name) as client:
                assert client.recv(1) == b"\x00"
                tcp_egress_wire.write_frame(client, b"I", b"local")
                assert _read_frame(client) == (b"O", b"local")
                assert apply_revoke() is None
                assert retired.wait(3)
                assert not broker.network_grant_status(state.target.destination).traffic_stopped
                assert_pending()
                _assert_tcp_stream_withdrawn(client)
                release.set()
                with broker._condition:
                    assert broker._condition.wait_for(
                        lambda: not broker._policy_streams, timeout=3
                    )
        finally:
            release.set()
    inspections = _count_inspections(monkeypatch, state.provider)
    monkeypatch.setattr(
        state.owned.grants, "revoke", lambda *args, **kwargs: pytest.fail("revoke retry mutation")
    )
    assert apply_revoke(retry=True).status == "revoked"
    assert len(inspections) == 1
    assert not await state.allowed()
    if state.mode == "http":
        assert await state.allowed(path="/baseline/ok")


def _commit_withdrawal(state, operation_id):
    requester = state.store.current.requester
    state.operations.execute(
        authenticated(requester), command(state.store, requester, "revoke", operation_id)
    )
    return state.store.record.intent


def _deliver_withdrawal(state, intent, *, retry=False):
    requester = state.store.current.requester
    return state.operations.apply_pending(
        authenticated(requester),
        state.intent.key,
        intent.operation_id,
        intent.operation_id + "-ack",
        state.adapter.bind(intent),
        state.adapter,
        retry=retry,
    )


def _recovery_command(state, observation=None, operation_id="recovery"):
    record = state.store.record
    proof = state.adapter.export_revoke_evidence(
        state.intent,
        state.binding,
        revision=record.revision,
        pending_operation=record.pending_operation,
    )
    if observation is not None:
        assert proof.observation is observation
    correction = replace(
        command(state.store, state.store.current.requester, "recover_revoke", operation_id),
        expected_pending_operation=record.pending_operation,
        expected_provider_version=proof.observation.grant.version,
    )
    return correction, proof


@pytest.mark.parametrize("provider_limit", [29.75, 60], ids=["capped", "lost-reply"])
async def test_actual_adapter_recovers_conflicted_withdrawal(real_launch, monkeypatch):
    state = real_launch
    # The withdrawal is decided before a delayed approval reaches the host.
    stale = _commit_withdrawal(state, "stale-withdrawal")
    assert stale.expected_version == 0
    original_change = state.provider.change

    def lose_approval_reply(change):
        observed = original_change(change)
        return observed if change.expires_at is None else None

    monkeypatch.setattr(state.provider, "change", lose_approval_reply)
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is None
    destination = state.target.destination
    initial = state.owned.grants.inspect(destination.host, destination.port)
    assert initial.version == 1 and state.store.current.provider.version == 0
    assert state.reading[0].monotonic < initial.expires_at
    assert _deliver_withdrawal(state, stale) is None
    assert state.store.record.status == "revoking"
    assert state.owned.grants.allows(destination.host, destination.port)
    inspections = _count_inspections(monkeypatch, state.provider)
    observed = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert observed.grant.version == 1 and len(inspections) == 1
    inspection = state.operations.inspect(
        authenticated(state.reviewer), state.intent.key, state.binding, observed
    )
    assert not inspection.effective and inspection.pending_operation == stale.operation_id
    correction, proof = _recovery_command(state, observed)
    lookups, commits = len(state.store.lookups), state.store.commit_calls
    receipt = state.operations.execute(
        authenticated(state.store.current.requester), correction, recovery=proof
    )
    assert receipt.status == "revoking"
    assert len(state.store.lookups) == lookups + 1 and state.store.commit_calls == commits + 1
    corrected = state.store.record.intent
    assert corrected.expected_version == 1 and corrected.destination == stale.destination
    assert state.store.record.approval_intent == state.intent
    assert state.intent.expires_at == state.store.record.request.expires_at
    late, _ = _recovery_command(state, observed, "late-proof")
    with pytest.raises(GrantOperationError, match="stale_recovery"):
        state.operations.execute(
            authenticated(state.store.current.requester), late, recovery=proof
        )
    inspections.clear()
    assert _deliver_withdrawal(state, stale, retry=True) is None
    assert not inspections
    writes = []
    original_revoke = state.owned.grants.revoke

    def revoke_once(*args, **kwargs):
        writes.append(kwargs)
        return original_revoke(*args, **kwargs)

    monkeypatch.setattr(state.owned.grants, "revoke", revoke_once)
    state.advance(1)
    assert _deliver_withdrawal(state, corrected).status == "revoked"
    assert len(writes) == 1 and writes[0]["expected_version"] == 1
    assert state.reading[0].monotonic < initial.expires_at
    assert not state.owned.grants.allows(destination.host, destination.port)
    assert state.owned.grants.inspect(destination.host, destination.port).version == 2
    binding = state.adapter.bind(corrected)
    current = state.adapter.inspect_sandbox_network_change(corrected, binding)
    final = state.operations.inspect(
        authenticated(state.reviewer), state.intent.key, binding, current
    )
    assert final.confirmation == "confirmed" and final.revocation_complete
    assert final.pending_operation is None and not final.effective
    commits = state.store.commit_calls
    assert (
        state.operations.execute(
            authenticated(state.store.current.requester), correction, recovery=proof
        )
        == receipt
    )
    assert _deliver_withdrawal(state, corrected, retry=True).status == "revoked"
    assert state.store.commit_calls == commits and len(writes) == 1
    assert "stale-withdrawal-ack" not in state.store.receipts
    assert "ack" not in state.store.receipts


@pytest.mark.parametrize("provider_limit", [29.75, 60], ids=["capped", "original"])
async def test_expired_recovery_proof_leaves_closure_unconfirmed(real_launch):
    state = real_launch
    stale = _commit_withdrawal(state, "stale-withdrawal")
    state.adapter.apply_sandbox_network_change(state.intent, state.binding)
    assert _deliver_withdrawal(state, stale) is None
    observed = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    _, proof = _recovery_command(state, observed)
    assert proof.observation is observed
    state.advance(math.ceil(state.binding.change.expires_at - state.reading[0].monotonic) + 1)
    current = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert current.grant.version == 2 and current.effective_expires_at is None
    assert current.remaining_access in ("none", "independent")
    before = state.store.record
    with pytest.raises(GrantBindingError, match="unrelated_observation"):
        state.adapter.export_revoke_evidence(
            state.intent,
            state.binding,
            revision=state.store.record.revision,
            pending_operation=stale.operation_id,
        )
    assert state.store.record == before
    inspection = state.operations.inspect(
        authenticated(state.reviewer), state.intent.key, state.adapter.bind(stale), current
    )
    assert (
        inspection.confirmation == "unknown" and inspection.pending_operation == stale.operation_id
    )
    assert not inspection.revocation_complete and not inspection.effective
    assert _deliver_withdrawal(state, stale, retry=True) is None


@pytest.mark.parametrize("provider_limit", [29.75])
async def test_expired_unacknowledged_permission_cannot_invent_provider_version(real_launch):
    state = real_launch
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is not None
    state.advance(31)
    observed = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert observed.grant.version == 2 and observed.effective_expires_at is None
    withdrawal = _commit_withdrawal(state, "fresh-withdrawal")
    assert withdrawal.expected_version == state.store.record.last_acknowledged_version == 0
    assert _deliver_withdrawal(state, withdrawal) is None
    assert (
        state.owned.grants.inspect(
            state.target.destination.host, state.target.destination.port
        ).version
        == 2
    )
    assert state.store.record.status == "revoking"
    assert state.store.record.pending_operation == withdrawal.operation_id
    assert not state.owned.grants.allows(
        state.target.destination.host, state.target.destination.port
    )


async def test_lost_utc_trust_withdraws_once_but_never_acknowledges(real_launch, monkeypatch):
    state = real_launch
    assert state.apply().status == "approved"
    deadline = state.binding.change.expires_at
    changes = []
    original_change = state.provider.change

    def once(change):
        changes.append(change)
        return original_change(change)

    monkeypatch.setattr(state.provider, "change", once)
    state.reading[0] = replace(state.reading[0], wall=state.reading[0].wall + timedelta(seconds=1))
    withdrawal = _commit_withdrawal(state, "withdraw-without-utc")
    assert withdrawal.expected_version == 1
    binding = state.adapter.bind(withdrawal)
    assert binding.host_clock_bound_us is None
    assert not changes
    receipt = _deliver_withdrawal(state, withdrawal)
    assert receipt.confirmation == "pending" and receipt.may_have_applied
    assert receipt.refusal == "host_clock_bound_unavailable"
    assert state.store.record.last_acknowledged_version == 1
    assert len(changes) == 1 and changes[0].expires_at is None
    destination = state.target.destination
    assert state.owned.grants.inspect(destination.host, destination.port).version == 2
    assert not state.owned.grants.allows(destination.host, destination.port)
    assert state.binding.change.expires_at == deadline
    closed = state.provider.inspect(state.target.host_launch, destination)
    monkeypatch.setattr(state.provider, "inspect", lambda *_: closed)
    binding = state.adapter.bind(withdrawal)
    for retry in (False, True):
        assert _deliver_withdrawal(state, withdrawal, retry=retry) == receipt
        status = state.operations.inspect(authenticated(state.reviewer), state.intent.key)
        assert status.confirmation == "pending"
        assert status.pending_operation == withdrawal.operation_id
        assert not status.effective and not status.revocation_complete
    assert len(changes) == 1
    assert state.store.receipts[withdrawal.operation_id + "-ack"] == receipt
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        state.adapter.export_observation_interval(withdrawal, binding, closed)


async def test_retired_untimed_withdrawal_preserves_reserved_pending_receipt(
    real_launch, monkeypatch
):
    state = real_launch
    assert state.apply().confirmation == "confirmed"
    deadline = state.binding.change.expires_at
    state.reading[0] = replace(state.reading[0], wall=state.reading[0].wall + timedelta(seconds=1))
    withdrawal = _commit_withdrawal(state, "retired-withdrawal")
    binding = state.adapter.bind(withdrawal)
    assert binding.host_clock_bound_us is None
    state.adapter.retire()
    monkeypatch.setattr(state.provider, "change", lambda *_: pytest.fail("retired mutation"))
    monkeypatch.setattr(state.provider, "inspect", lambda *_: pytest.fail("retired inspection"))

    def deliver(*, retry=False):
        return state.operations.apply_pending(
            authenticated(state.store.current.requester),
            state.intent.key,
            withdrawal.operation_id,
            "retired-ack",
            binding,
            state.adapter,
            retry=retry,
        )

    with pytest.raises(GrantBindingError, match="retired_binding"):
        deliver()
    receipt = state.store.receipts["retired-ack"]
    assert receipt.confirmation == "pending" and receipt.may_have_applied
    assert receipt.refusal == "host_clock_bound_unavailable"
    assert deliver() == deliver(retry=True) == receipt
    assert state.store.record.last_acknowledged_version == 1
    status = state.operations.inspect(authenticated(state.reviewer), state.intent.key)
    assert not status.effective and not status.revocation_complete
    assert status.pending_operation == withdrawal.operation_id
    observed = state.owned.grants.inspect(
        state.target.destination.host, state.target.destination.port
    )
    assert observed.version == 1 and observed.expires_at == deadline
    assert await state.allowed()


@pytest.mark.parametrize(
    "host_skew,project_bound,monotonic_anchor,grant_duration",
    [
        pytest.param(0, 0, 100, 30, id="aligned"),
        pytest.param(0.125, 125_000, 100, 30, id="nonzero"),
        pytest.param(0.25, 0, 100, 30, id="integral-control"),
        pytest.param(0.25, 0, 100, 29.1, id="fractional-duration"),
        pytest.param(0.25, 0, 100.01, 30, id="fractional-anchor"),
    ],
)
async def test_actual_authenticated_reply_uses_stored_version_without_provider_lookup(
    real_launch, monkeypatch
):
    state = real_launch
    observed = state.adapter.apply_sandbox_network_change(state.intent, state.binding)
    assert observed is not None
    exported = state.adapter.export_observation_interval(state.intent, state.binding, observed)
    assert state.store.record.last_acknowledged_version == 0
    assert state.store.current.provider.version == 0
    bound = state.store.project_clock_bound_us
    reply = TrustedGrantConfirmation(
        state.intent,
        observed.grant.version,
        "enforced",
        exported.expires_at_us - bound,
        exported.latest_expiry_us + bound,
        exported.host_clock_bound_us,
    )
    before = len(state.store.lookups), state.store.commit_calls
    with monkeypatch.context() as local:
        local.setattr(
            state.owned.grants, "inspect", lambda *_: pytest.fail("separate version lookup")
        )
        receipt = state.operations.confirm(
            authenticated(state.reviewer),
            state.intent.key,
            state.intent.operation_id,
            "portable-ack",
            reply,
        )
    assert (len(state.store.lookups), state.store.commit_calls) == (before[0] + 1, before[1] + 1)
    assert receipt.confirmation == "confirmed"
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    assert receipt.actual_expires_at == epoch + timedelta(microseconds=reply.earliest_expiry_us)
    assert reply.latest_expiry_us <= (state.intent.expires_at - epoch) // timedelta(microseconds=1)
    assert receipt.actual_expires_at <= state.intent.expires_at
    if exported.host_clock_bound_us:
        assert receipt.actual_expires_at < state.intent.expires_at
    assert state.store.record.last_acknowledged_version == 1
    assert state.store.current.provider.version == 0
    status = state.operations.inspect(authenticated(state.reviewer), state.intent.key, reply=reply)
    assert status.confirmation == "confirmed" and status.effective
    assert status.actual_expires_at == receipt.actual_expires_at
    before = state.store.commit_calls
    assert (
        state.operations.confirm(
            authenticated(state.reviewer),
            state.intent.key,
            state.intent.operation_id,
            "portable-ack",
            reply,
        )
        == receipt
    )
    assert state.store.commit_calls == before
    withdrawal = _commit_withdrawal(state, "withdraw-after-ack")
    assert withdrawal.expected_version == withdrawal.last_acknowledged_version == 1
    before = state.store.record, state.store.commit_calls
    with pytest.raises(GrantOperationError, match="stale_intent") as late:
        state.operations.confirm(
            authenticated(state.reviewer),
            state.intent.key,
            state.intent.operation_id,
            "late-approval-ack",
            reply,
        )
    assert late.value.may_have_applied
    assert (state.store.record, state.store.commit_calls) == before
    assert _deliver_withdrawal(state, withdrawal).confirmation == "confirmed"
    assert state.store.record.last_acknowledged_version == 2
    assert state.store.current.provider.version == 0
    stale = state.operations.inspect(authenticated(state.reviewer), state.intent.key, reply=reply)
    assert not stale.effective and not stale.revocation_complete
    assert stale.confirmation == "unknown"


@pytest.mark.parametrize("provider_limit,host_skew,project_bound", [(30 - 0.0000005, 2**-24, 0)])
async def test_submicrosecond_provider_clip_keeps_integer_reply_conservative(real_launch):
    state = real_launch
    observed = state.adapter.apply_sandbox_network_change(state.intent, state.binding)
    assert observed is not None
    exported = state.adapter.export_observation_interval(state.intent, state.binding, observed)
    approved = state.intent.expires_at - timedelta(microseconds=1)
    assert exported.expires_at_us < exported.latest_expiry_us
    reply = TrustedGrantConfirmation(
        state.intent,
        observed.grant.version,
        "enforced",
        exported.expires_at_us,
        exported.latest_expiry_us,
        exported.host_clock_bound_us,
    )
    receipt = state.operations.confirm(
        authenticated(state.reviewer),
        state.intent.key,
        state.intent.operation_id,
        "precision-ack",
        reply,
    )
    assert receipt.confirmation == "confirmed" and receipt.actual_expires_at == approved
    assert state.store.record.request.expires_at == state.intent.expires_at
    state.advance(1)
    duplicate = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert duplicate.grant.expires_at == observed.grant.expires_at < 130


async def test_missing_host_guarantee_refuses_actual_owner_grant_and_renewal(
    real_launch, monkeypatch
):
    state = real_launch
    local = LocalGrantTarget(
        state.intent.key, state.target, "sandbox", state.binding.change.generation, 60
    )
    unavailable = LaunchGrantAdapter(
        local, state.provider, None, lambda: pytest.fail("OS estimate")
    )
    changes = []
    original = state.provider.change

    def counted(change):
        changes.append(change)
        return original(change)

    monkeypatch.setattr(state.provider, "change", counted)
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        unavailable.bind(state.intent)
    assert not changes
    assert state.apply().confirmation == "confirmed"
    assert len(changes) == 1
    requester = state.store.current.requester
    state.advance(1)
    renewal = replace(
        state.store.record.request,
        request_id="renewed",
        previous_request_id=state.intent.request_id,
        requested_at=state.reading[0].wall,
        expires_at=state.intent.expires_at + timedelta(seconds=1),
        expected_version=state.store.record.last_acknowledged_version,
    )
    state.operations.execute(
        authenticated(requester),
        command(state.store, requester, "request", "renew-request", renewal),
    )
    state.operations.execute(
        authenticated(state.reviewer),
        command(state.store, state.reviewer, "approve", "renew-approve"),
    )
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        unavailable.bind(state.store.record.intent)
    assert len(changes) == 1
    assert state.store.record.last_acknowledged_version == 1


async def test_conditional_correction_without_utc_removes_once_with_pending_receipt(real_launch):
    state = real_launch
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is not None
    assert state.store.record.last_acknowledged_version == 0
    original_deadline = state.binding.change.expires_at
    state.reading[0] = replace(state.reading[0], wall=state.reading[0].wall + timedelta(seconds=1))
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        state.adapter.bind(replace(state.intent, operation_id="new-grant"))
    stale = _commit_withdrawal(state, "untimed-stale")
    pending = _deliver_withdrawal(state, stale)
    assert pending.confirmation == "pending" and pending.may_have_applied
    destination = state.target.destination
    assert state.owned.grants.inspect(destination.host, destination.port).version == 1
    assert state.adapter.inspect_sandbox_network_change(state.intent, state.binding) is None
    correction, proof = _recovery_command(state)
    assert proof.observation.grant.version == 1
    state.operations.execute(
        authenticated(state.store.current.requester), correction, recovery=proof
    )
    corrected = state.store.record.intent
    assert corrected.expected_version == 1 and corrected.last_acknowledged_version == 0
    result = _deliver_withdrawal(state, corrected)
    assert result.confirmation == "pending" and result.refusal == "host_clock_bound_unavailable"
    assert result.may_have_applied and state.store.record.last_acknowledged_version == 0
    assert state.owned.grants.inspect(destination.host, destination.port).version == 2
    assert not state.owned.grants.allows(destination.host, destination.port)
    assert state.binding.change.expires_at == original_deadline
    assert _deliver_withdrawal(state, corrected, retry=True) == result
    status = state.operations.inspect(authenticated(state.reviewer), state.intent.key)
    assert not status.effective and not status.revocation_complete
    assert status.confirmation == "pending" and status.pending_operation == corrected.operation_id
