"""Committed project intents against the real local provider and socket fixtures."""

import asyncio
import math
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import timedelta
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
from omnigent.host.network_control import HttpNetworkDestination, NetworkControlLaunch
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
    TrustedRevokeEvidence,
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


@pytest.fixture(params=["http", "named-tcp"])
async def real_launch(
    request, current, grant_request, ca_paths, local_destination, broker_dir, provider_limit
):
    mode = request.param
    reading = [ClockReading(current.now, 100.0)]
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
            0.125 if provider_limit < 30 else 0,
            160.0,
            project_clock_bound_us=125_000 if provider_limit < 30 else 0,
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
            grant_request, launch=target.launch, capability=capability, expected_version=0
        )

        class CurrentGrantStore(MemoryGrantStore):
            def lookup(self, key, actor, operation_id):
                # Fixture snapshots represent the separately trusted project lookup.
                snapshot = owned.grants.inspect(destination.host, destination.port)
                self.current = replace(
                    self.current,
                    now=reading[0].wall,
                    provider=replace(self.current.provider, version=snapshot.version),
                )
                return super().lookup(key, actor, operation_id)

        store = CurrentGrantStore(context, target, (context.requester, *context.reviewers))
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
    assert state.apply(retry=True).status == "approved"
    assert len(inspections) == 1 and len(changes) == 1
    assert len(explicit_reads) == 1
    assert state.store.record.pending_operation is None
    assert len(state.store.audit) == 3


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


@pytest.mark.parametrize("provider_limit", [29.75])
async def test_shorter_provider_limit_is_enforced_but_not_acknowledged(real_launch):
    state = real_launch
    assert state.binding.change.expires_at <= 129.75
    with pytest.raises(GrantOperationError, match="unverified_binding"):
        state.apply()
    destination = state.target.destination
    assert state.owned.grants.inspect(destination.host, destination.port).version == 0
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is None
    assert state.store.record.pending_operation == state.intent.operation_id
    assert await state.allowed()
    state.advance(30)
    assert not await state.allowed()
    with pytest.raises(GrantBindingError, match="expired_grant"):
        state.adapter.apply_sandbox_network_change(state.intent, state.binding)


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


def _recovery_command(state, observation, operation_id="recovery"):
    record = state.store.record
    proof = TrustedRevokeEvidence(
        record.revision, record.pending_operation, state.binding, observation
    )
    correction = replace(
        command(state.store, state.store.current.requester, "recover_revoke", operation_id),
        expected_pending_operation=record.pending_operation,
        expected_provider_version=observation.grant.version,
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
    correction, proof = _recovery_command(state, observed)
    state.advance(math.ceil(state.binding.change.expires_at - state.reading[0].monotonic) + 1)
    current = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert current.grant.version == 2 and current.effective_expires_at is None
    assert current.remaining_access in ("none", "independent")
    before = state.store.record
    with pytest.raises(GrantOperationError, match="unverified_deadline"):
        state.operations.execute(
            authenticated(state.store.current.requester), correction, recovery=proof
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
async def test_fresh_withdrawal_after_capped_permission_expires(real_launch):
    state = real_launch
    assert state.adapter.apply_sandbox_network_change(state.intent, state.binding) is None
    state.advance(31)
    observed = state.adapter.inspect_sandbox_network_change(state.intent, state.binding)
    assert observed.grant.version == 2 and observed.effective_expires_at is None
    withdrawal = _commit_withdrawal(state, "fresh-withdrawal")
    assert withdrawal.expected_version == 2
    assert _deliver_withdrawal(state, withdrawal).status == "revoked"
    assert (
        state.owned.grants.inspect(
            state.target.destination.host, state.target.destination.port
        ).version
        == 3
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
    renewal = replace(state.intent, operation_id="renew", request_id="renew", expected_version=1)
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        state.adapter.bind(renewal)
    assert not changes
    withdrawal = _commit_withdrawal(state, "withdraw-without-utc")
    assert withdrawal.expected_version == 1
    assert _deliver_withdrawal(state, withdrawal) is None
    assert len(changes) == 1 and changes[0].expires_at is None
    destination = state.target.destination
    assert state.owned.grants.inspect(destination.host, destination.port).version == 2
    assert not state.owned.grants.allows(destination.host, destination.port)
    assert state.binding.change.expires_at == deadline
    closed = state.provider.inspect(state.target.host_launch, destination)
    monkeypatch.setattr(state.provider, "inspect", lambda *_: closed)
    binding = state.adapter.bind(withdrawal)
    for retry in (False, True):
        assert _deliver_withdrawal(state, withdrawal, retry=retry) is None
        status = state.operations.inspect(authenticated(state.reviewer), state.intent.key)
        assert status.confirmation == "pending"
        assert status.pending_operation == withdrawal.operation_id
        assert not status.effective and not status.revocation_complete
    assert len(changes) == 1
    assert withdrawal.operation_id + "-ack" not in state.store.receipts
    with pytest.raises(GrantBindingError, match="host_clock_guarantee_unavailable"):
        state.adapter.export_observation_interval(withdrawal, binding, closed)
