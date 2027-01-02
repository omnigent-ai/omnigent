"""Atomic grant intents using isolated memory, with no database or live RPC."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Lock

import pytest

from omnigent.factory.access import FactoryCaller
from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlLaunch,
    NetworkDestination,
    NetworkGrantChange,
    NetworkGrantObservation,
)
from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.grants import SandboxNetworkGrants
from omnigent.planes.grant_decisions import GrantActor, HttpCapability, NamedTcpCapability
from omnigent.planes.grant_operations import (
    MAX_REQUEST_IDS,
    AuthenticatedGrantActor,
    GrantCommand,
    GrantDestination,
    GrantKey,
    GrantLookup,
    GrantOperationError,
    GrantOperations,
    TrustedGrantConfirmation,
    TrustedHostBinding,
    TrustedRevokeEvidence,
    _VerifiedRevokeEvidence,
    compare_grant_expiry,
)
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ
from tests.planes.test_grant_decisions import HTTP as HTTP_CAPABILITY
from tests.planes.test_grant_decisions import TCP as TCP_CAPABILITY
from tests.planes.test_grant_decisions import capability as capability
from tests.planes.test_grant_decisions import current as current
from tests.planes.test_grant_decisions import grant_request as grant_request

HTTP = HttpNetworkDestination("api.example.test", 443)
TCP = TcpEgressRoute("database", "db.example.test", 5432)


class GrantProvider:
    """One launch/destination fixture backed by the shared host grant primitive."""

    def __init__(self, launch: NetworkControlLaunch, destination: NetworkDestination) -> None:
        self.launch = launch
        self.destination = destination
        self.now = 100.0
        self.grants = SandboxNetworkGrants(
            {(destination.host, destination.port)}, max_duration=30, clock=lambda: self.now
        )
        self.accepted: NetworkGrantChange | None = None
        self.live_streams = False
        self.independent = False
        self.independent_deadline: float | None = None
        self.inspections = 0

    def inspect(
        self, launch: NetworkControlLaunch, destination: NetworkDestination
    ) -> NetworkGrantObservation:
        assert launch == self.launch and destination == self.destination
        self.inspections += 1
        snapshot = self.grants.inspect(destination.host, destination.port)
        return NetworkGrantObservation(
            launch,
            destination,
            snapshot,
            self.now,
            self.accepted,
            "grant"
            if snapshot.allowed_at_inspection
            else (
                "independent" if self.independent else "unknown" if self.live_streams else "none"
            ),
            snapshot.expires_at if snapshot.allowed_at_inspection else self.independent_deadline,
            not self.live_streams,
        )

    def change(self, change: NetworkGrantChange) -> NetworkGrantObservation:
        assert change.launch == self.launch and change.destination == self.destination
        destination = change.destination
        conditions = {"generation": change.generation, "expected_version": change.expected_version}
        applied = (
            self.grants.revoke(destination.host, destination.port, **conditions)
            if change.expires_at is None
            else self.grants.grant(
                destination.host, destination.port, expires_at=change.expires_at, **conditions
            )
        )
        if applied:
            self.accepted = change
        return self.inspect(change.launch, destination)


class MemoryGrantStore:
    """Operation CAS/receipt double; equality does not prove database authority predicates."""

    def __init__(self, context, destination, actors):
        self.key = GrantKey(0, context.project.id, "grant")
        self.current = context
        self.destination = destination
        self.actors = {actor.key: actor for actor in actors}
        self.generations = {actor.key.principal_id: "account-1" for actor in actors}
        self.record = None
        self.receipts = {}
        self.audit = []
        self.lookups = []
        self.lock = Lock()
        self.in_transaction = False
        self.before_commit: Callable[[], None] | None = None
        self.fail_audit = False
        self.commit_calls = 0
        self.project_clock_bound_us = 0

    def _snapshot(self, key, actor, operation_id):
        assert key == self.key
        return GrantLookup(
            key,
            replace(self.current, latest=self.record.latest if self.record else None),
            self.actors[actor],
            tuple(self.generations.items()),
            self.destination,
            self.record,
            self.receipts.get(operation_id),
            self.receipts.get(self.record.pending_operation) if self.record else None,
            self.project_clock_bound_us,
        )

    def lookup(self, key, actor, operation_id):
        with self.lock:
            self.lookups.append((key, actor, operation_id))
            return deepcopy(self._snapshot(key, actor, operation_id))

    def commit(self, expected, record, receipt, audit):
        self.commit_calls += 1
        if self.before_commit:
            self.before_commit()
        with self.lock:
            self.in_transaction = True
            try:
                # Simulate a conditional conflict; the real adapter must enforce
                # keyed authority predicates transactionally, not compare snapshots.
                fresh = self._snapshot(
                    expected.key, expected.actor.key, receipt.command.operation_id
                )
                if fresh != expected or receipt.command.operation_id in self.receipts:
                    return False
                if self.fail_audit:
                    raise RuntimeError("injected audit failure")
                self.record = record
                self.receipts[receipt.command.operation_id] = receipt
                self.audit.append(audit)
                return True
            finally:
                self.in_transaction = False


class HostService:
    """In-process stand-in for the future host-routed service-identity call."""

    def __init__(self, store, provider):
        self.store = store
        self.provider = provider
        self.calls = []
        self.inspection_calls = []
        self.mode = "normal"

    def apply_sandbox_network_change(self, intent, binding):
        assert not self.store.in_transaction
        assert intent.operation_id in self.store.receipts
        assert self.store.record.intent == intent
        self.calls.append(binding.change)
        if self.mode == "unimplemented":
            raise NotImplementedError("UNIMPLEMENTED")
        if self.mode == "timeout_before":
            raise TimeoutError
        if self.mode == "connection":
            raise ConnectionError
        observed = self.provider.change(binding.change)
        return self._reply(observed)

    def inspect_sandbox_network_change(self, intent, binding):
        assert not self.store.in_transaction
        self.inspection_calls.append(binding.change)
        if self.mode == "unimplemented":
            raise NotImplementedError("UNIMPLEMENTED")
        if self.mode == "timeout_before":
            raise TimeoutError
        if self.mode == "connection":
            raise ConnectionError
        return self._reply(
            self.provider.inspect(binding.change.launch, binding.change.destination)
        )

    def _reply(self, observed):
        assert observed is not None
        if self.mode == "timeout_after":
            raise TimeoutError
        if self.mode == "empty":
            return None
        if self.mode == "unknown":
            return replace(observed, remaining_access="unknown")
        if self.mode == "replacement":
            return replace(observed, launch=replace(observed.launch, runner_id="replacement"))
        return observed


@pytest.fixture
def scenario(current, grant_request):
    destination = HTTP if isinstance(current.provider.capability, HttpCapability) else TCP
    capability = current.provider.capability if destination == HTTP else NamedTcpCapability(TCP)
    context = replace(
        current,
        limits=replace(current.limits, tcp_routes=(TCP,)),
        provider=replace(current.provider, capability=capability, version=0),
    )
    request = replace(grant_request, capability=capability, expected_version=0)
    launch = NetworkControlLaunch("host", context.accountable_role.active_session_id, "runner")
    target = GrantDestination(context.provider.launch, launch, destination, capability)
    owner = GrantActor(FactoryCaller("owner@example.test", context.project, LEVEL_MANAGE))
    store = MemoryGrantStore(context, target, (context.requester, *context.reviewers, owner))
    operations = GrantOperations(store)
    provider = GrantProvider(launch, destination)
    return store, operations, request, HostService(store, provider), owner


def authenticated(actor):
    return AuthenticatedGrantActor(actor, "account-1", 0)


def command(store, actor, action, operation_id, request=None):
    return GrantCommand(
        store.key,
        operation_id,
        actor.key,
        action,
        store.record.revision if store.record else 0,
        request,
    )


def request_and_approve(scenario):
    store, operations, request, _, _ = scenario
    requester, reviewer = store.current.requester, store.current.reviewers[0]
    operations.execute(
        authenticated(requester), command(store, requester, "request", "request-op", request)
    )
    approval = command(store, reviewer, "approve", "approve-op")
    receipt = operations.execute(authenticated(reviewer), approval)
    return reviewer, approval, receipt


def binding_for(store, host, deadline=110.0):
    intent = store.record.intent
    target = intent.destination.destination
    snapshot = host.provider.grants.inspect(target.host, target.port)
    return TrustedHostBinding(
        intent,
        NetworkGrantChange(
            intent.destination.host_launch,
            target,
            snapshot.generation,
            intent.expected_version,
            deadline if intent.expires_at else None,
        ),
        bound_expires_at=intent.expires_at,
        host_clock_bound_us=0,
    )


def portable_confirmation(intent, *, earliest=None, latest=None, host_bound=0):
    """Explicit verified UTC inputs; never derive them from the fake provider clock."""
    return TrustedGrantConfirmation(
        intent,
        intent.expected_version + 1,
        "removed" if intent.expires_at is None else "enforced",
        earliest,
        latest,
        host_bound,
    )


@pytest.mark.parametrize(
    "capability", [HTTP_CAPABILITY, TCP_CAPABILITY], ids=["http", "named-tcp"]
)
def test_commit_then_confirmation_and_fresh_inspection(scenario):
    store, operations, _, host, _ = scenario
    reviewer, approval, receipt = request_and_approve(scenario)
    assert receipt.status == "approved" and host.calls == []
    assert not operations.inspect(authenticated(reviewer), store.key).effective
    assert len(store.lookups) == 3
    binding = binding_for(store, host)
    acknowledged = operations.apply_pending(
        authenticated(reviewer), store.key, approval.operation_id, "ack-op", binding, host
    )
    assert acknowledged.status == "approved" and len(host.calls) == 1
    assert (
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack-op", binding, host
        )
        == acknowledged
    )
    assert len(host.calls) == 1
    assert store.record.pending_operation is None
    assert not operations.inspect(authenticated(reviewer), store.key).effective
    observation = host.provider.inspect(binding.change.launch, binding.change.destination)
    assert operations.inspect(authenticated(reviewer), store.key, binding, observation).effective
    store.current = replace(store.current, now=store.record.request.expires_at)
    assert not operations.inspect(
        authenticated(reviewer), store.key, binding, observation
    ).effective
    assert len(store.audit) == 3
    event = asdict(store.audit[-1])
    assert set(event) == {"key", "operation_id", "actor", "action", "revision", "at"}
    assert "example.test" not in repr(
        {key: value for key, value in event.items() if key != "actor"}
    )


@pytest.mark.parametrize("actions", [("approve", "deny"), ("approve", "approve")])
def test_competing_decisions_have_one_receipt_and_audit(scenario, actions):
    store, operations, request, host, _ = scenario
    requester, reviewer = store.current.requester, store.current.reviewers[0]
    operations.execute(
        authenticated(requester), command(store, requester, "request", "request-op", request)
    )
    competitors = [
        command(store, reviewer, action, f"decision-{index}")
        for index, action in enumerate(actions)
    ]
    barrier = Barrier(2)
    store.before_commit = lambda: barrier.wait(timeout=5)

    def decide(candidate):
        try:
            return operations.execute(authenticated(reviewer), candidate)
        except GrantOperationError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, competitors))
    assert sum(result == "conditional_conflict" for result in results) == 1
    assert len(store.receipts) == len(store.audit) == 2
    assert store.record.revision == 2 and host.calls == []


@pytest.mark.parametrize("creation", [False, True])
def test_store_conflict_rolls_back_creation_or_decision(scenario, creation):
    """Exercise operation rollback, not the eventual store's authority predicates."""
    store, operations, request, host, _ = scenario
    requester, reviewer = store.current.requester, store.current.reviewers[0]
    if not creation:
        operations.execute(
            authenticated(requester), command(store, requester, "request", "request-op", request)
        )
    actor = requester if creation else reviewer
    candidate = command(
        store, actor, "request" if creation else "approve", "raced", request if creation else None
    )
    before = (store.record, dict(store.receipts), list(store.audit))

    def conflict():
        store.before_commit = None
        store.current = replace(
            store.current, limits=replace(store.current.limits, revision="new-policy")
        )

    store.before_commit = conflict
    with pytest.raises(GrantOperationError, match="conditional_conflict"):
        operations.execute(authenticated(actor), candidate)
    assert (store.record, store.receipts, store.audit) == before
    assert not host.calls


def test_exact_retries_conflicting_reuse_and_audit_rollback(scenario):
    store, operations, request, host, _ = scenario
    requester = store.current.requester
    candidate = command(store, requester, "request", "request-op", request)
    store.fail_audit = True
    with pytest.raises(RuntimeError, match="audit failure"):
        operations.execute(authenticated(requester), candidate)
    assert store.record is None and not store.receipts and not store.audit and not host.calls
    store.fail_audit = False
    first = operations.execute(authenticated(requester), candidate)
    assert operations.execute(authenticated(requester), candidate) == first
    with pytest.raises(GrantOperationError, match="conflicting_operation_id"):
        operations.execute(
            authenticated(requester),
            replace(
                candidate,
                request=replace(request, expires_at=request.expires_at + timedelta(seconds=1)),
            ),
        )
    assert len(store.audit) == 1


@pytest.mark.parametrize(
    "mode",
    [
        "unimplemented",
        "timeout_before",
        "timeout_after",
        "connection",
        "empty",
        "unknown",
        "replacement",
    ],
)
def test_ambiguous_host_outcome_stays_pending_and_retries_exact_command(scenario, mode):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    host.mode = mode
    assert (
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack-op", binding, host
        )
        is None
    )
    assert store.record.pending_operation == approval.operation_id
    assert "ack-op" not in store.receipts and len(store.audit) == 2
    assert host.calls == [binding.change] and host.provider.inspections <= 1
    assert not operations.inspect(authenticated(reviewer), store.key).effective
    host.mode = "normal"
    inspections = host.provider.inspections
    retried = operations.apply_pending(
        authenticated(reviewer),
        store.key,
        approval.operation_id,
        "ack-op",
        binding,
        host,
        retry=True,
    )
    if mode in ("unimplemented", "timeout_before", "connection"):
        assert retried is None and store.record.pending_operation == approval.operation_id
    else:
        assert retried.status == "approved"
    assert host.calls == [binding.change] and host.inspection_calls == [binding.change]
    assert host.provider.inspections == inspections + 1


@pytest.mark.parametrize("fault", ["missing", "launch", "destination", "version"])
def test_untrusted_binding_never_sends(scenario, fault):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    if fault == "missing":
        binding = None
    elif fault == "launch":
        binding = replace(
            binding,
            change=replace(binding.change, launch=replace(binding.change.launch, host_id="other")),
        )
    elif fault == "destination":
        binding = replace(
            binding,
            change=replace(
                binding.change, destination=HTTP if binding.change.destination == TCP else TCP
            ),
        )
    else:
        binding = replace(binding, change=replace(binding.change, expected_version=10))
    before = (store.record, dict(store.receipts), list(store.audit), store.commit_calls)
    with pytest.raises(GrantOperationError, match="unverified_binding") as refused:
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
        )
    assert not refused.value.may_have_applied
    assert (store.record, store.receipts, store.audit, store.commit_calls) == before
    assert not host.calls and not host.inspection_calls


def test_requester_cannot_decide_and_terminal_grants_cannot_reopen(scenario):
    store, operations, request, host, _ = scenario
    requester, reviewer = store.current.requester, store.current.reviewers[0]
    operations.execute(
        authenticated(requester), command(store, requester, "request", "request-op", request)
    )
    with pytest.raises(GrantOperationError):
        operations.execute(
            authenticated(requester), command(store, requester, "approve", "self-op")
        )
    denial = command(store, reviewer, "deny", "deny-op")
    receipt = operations.execute(authenticated(reviewer), denial)
    assert receipt.status == "denied" and store.record.intent is None
    before = (store.record, store.commit_calls, list(store.audit))
    assert operations.execute(authenticated(reviewer), denial) == receipt
    for action in ("revoke", "recover_revoke", "approve"):
        with pytest.raises(GrantOperationError, match="terminal_grant"):
            operations.execute(
                authenticated(requester), command(store, requester, action, f"after-{action}")
            )
    with pytest.raises(GrantOperationError, match="terminal_or_pending"):
        operations.execute(
            authenticated(requester),
            command(store, requester, "request", "new-op", replace(request, request_id="new")),
        )
    assert (store.record, store.commit_calls, store.audit) == before
    assert not host.calls


@pytest.mark.parametrize(
    "phase",
    [
        "pending",
        "denied",
        "expired_pending",
        "expired_denied",
        "recovery",
        "approved_unapplied",
        "approved_applied",
        "successive_unapplied",
        "successive_applied",
    ],
)
def test_renewal_keeps_original_grant_withdrawable(scenario, phase):
    store, operations, request, host, owner = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    original_binding = binding_for(store, host)
    operations.apply_pending(
        authenticated(reviewer),
        store.key,
        approval.operation_id,
        "original-ack",
        original_binding,
        host,
    )
    if phase.startswith("successive"):
        older_binding = original_binding
        older_observed = host.provider.inspect(
            older_binding.change.launch, older_binding.change.destination
        )
        store.current = replace(store.current, now=store.current.now + timedelta(seconds=1))
        request = replace(
            request,
            request_id="prior-renewal",
            previous_request_id=request.request_id,
            requested_at=store.current.now,
            expires_at=request.expires_at + timedelta(seconds=1),
            expected_version=store.record.last_acknowledged_version,
        )
        operations.execute(
            authenticated(store.current.requester),
            command(store, store.current.requester, "request", "prior-request", request),
        )
        operations.execute(
            authenticated(reviewer), command(store, reviewer, "approve", "prior-approval")
        )
        original_binding = binding_for(store, host, deadline=111.0)
        operations.apply_pending(
            authenticated(reviewer),
            store.key,
            "prior-approval",
            "prior-ack",
            original_binding,
            host,
        )
    original = store.record
    assert original.last_acknowledged_approval == original.latest
    assert original.last_acknowledged_intent == original.intent
    requester = store.current.requester
    store.current = replace(store.current, now=store.current.now + timedelta(seconds=1))
    renewal = replace(
        request,
        request_id="renewal",
        previous_request_id=request.request_id,
        requested_at=store.current.now,
        expires_at=request.expires_at + timedelta(seconds=1),
        expected_version=original.last_acknowledged_version,
    )
    operations.execute(
        authenticated(requester), command(store, requester, "request", "renewal-request", renewal)
    )
    requested = store.record
    denial = command(store, reviewer, "deny", "renewal-denial")
    with pytest.raises(GrantOperationError, match="stale_revision"):
        operations.execute(
            authenticated(reviewer), replace(denial, expected_revision=original.revision)
        )
    assert store.record == requested and host.calls[-1] == original_binding.change
    approved_renewal = phase.startswith(("approved", "successive"))
    if approved_renewal:
        operations.execute(
            authenticated(reviewer), command(store, reviewer, "approve", "renewal-approval")
        )
        renewal_binding = binding_for(store, host, deadline=original_binding.change.expires_at + 1)
        if phase.endswith("unapplied"):
            before = (
                store.record,
                dict(store.receipts),
                list(store.audit),
                store.commit_calls,
                list(host.calls),
            )
            lookups = len(store.lookups)
            with pytest.raises(GrantOperationError, match="host_clock_bound_unavailable"):
                operations.apply_pending(
                    authenticated(reviewer),
                    store.key,
                    "renewal-approval",
                    "renewal-ack",
                    replace(renewal_binding, host_clock_bound_us=None),
                    host,
                )
            assert (
                store.record,
                store.receipts,
                store.audit,
                store.commit_calls,
                host.calls,
            ) == before
            assert len(store.lookups) == lookups + 1
        else:
            host.mode = "timeout_after"
            assert (
                operations.apply_pending(
                    authenticated(reviewer),
                    store.key,
                    "renewal-approval",
                    "renewal-ack",
                    renewal_binding,
                    host,
                )
                is None
            )
            host.mode = "normal"
    denied = phase in ("denied", "expired_denied", "recovery")
    if denied:
        denied_receipt = operations.execute(authenticated(reviewer), denial)
        assert denied_receipt.status == "approved"
        assert (
            denied_receipt.command == denial and denied_receipt.revision == requested.revision + 1
        )
        assert store.record.request == original.request
        assert store.record.intent == store.record.approval_intent == original.intent
        assert store.record.latest == replace(
            original.latest, request_ids=store.record.request_ids
        )
        before = (store.record, store.commit_calls, list(store.audit))
        assert operations.execute(authenticated(reviewer), denial) == denied_receipt
        with pytest.raises(GrantOperationError, match="conflicting_operation_id"):
            operations.execute(authenticated(reviewer), replace(denial, action="approve"))
        with pytest.raises(GrantOperationError, match="already_decided"):
            operations.execute(
                authenticated(reviewer), command(store, reviewer, "approve", "late-approval")
            )
        for request_id in (request.request_id, renewal.request_id):
            with pytest.raises(GrantOperationError, match="used_request_id"):
                operations.execute(
                    authenticated(requester),
                    command(
                        store,
                        requester,
                        "request",
                        f"reuse-{request_id}",
                        replace(renewal, request_id=request_id),
                    ),
                )
        assert (store.record, store.commit_calls, store.audit) == before
    expired = phase.startswith("expired")
    if expired:
        store.current = replace(store.current, now=original.request.expires_at)
        before = (store.record, store.commit_calls)
        if not denied:
            with pytest.raises(GrantOperationError, match="stale_request"):
                operations.execute(authenticated(reviewer), denial)
        with pytest.raises(
            GrantOperationError, match="expired_lineage" if denied else "terminal_or_pending"
        ):
            operations.execute(
                authenticated(requester),
                command(
                    store,
                    requester,
                    "request",
                    "after-expiry",
                    replace(renewal, request_id="fresh", previous_request_id=request.request_id),
                ),
            )
        assert (store.record, store.commit_calls) == before
    assert store.record.first_requested_at == original.first_requested_at
    assert store.record.request_ids == original.request_ids | {renewal.request_id}
    assert store.record.actual_expires_at == (
        None if approved_renewal else original.actual_expires_at
    )
    expected_approval = renewal_binding.intent if approved_renewal else original.intent
    assert store.record.approval_intent == expected_approval
    assert store.record.last_acknowledged_approval == original.latest
    assert store.record.last_acknowledged_intent == original.intent
    assert store.record.last_acknowledged_version == original.last_acknowledged_version
    observed = host.provider.inspect(
        original_binding.change.launch, original_binding.change.destination
    )
    inspected = operations.inspect(authenticated(owner), store.key, original_binding, observed)
    assert inspected.effective == (denied and not expired)
    applied_renewal = approved_renewal and phase.endswith("_applied")
    assert host.provider.accepted == (
        renewal_binding.change if applied_renewal else original_binding.change
    )
    calls_before_withdrawal = len(host.calls)
    revoke = command(store, owner, "revoke", "withdraw")
    operations.execute(authenticated(owner), revoke)
    assert store.record.intent.request_id == request.request_id
    assert store.record.intent.expected_version == original.last_acknowledged_version
    assert store.record.intent.expires_at is None
    assert not operations.inspect(
        authenticated(owner), store.key, original_binding, observed
    ).effective
    operation_id = "withdraw"
    expected_closed_version = original.last_acknowledged_version + 1 + int(applied_renewal)
    if phase == "recovery" or approved_renewal:
        first_binding = binding_for(store, host)
        host.mode = "timeout_before"
        if approved_renewal:
            store.project_clock_bound_us = None
            first_binding = replace(first_binding, host_clock_bound_us=None)
            lookups, commits = len(store.lookups), store.commit_calls
            reserved = operations.apply_pending(
                authenticated(owner), store.key, "withdraw", "first-ack", first_binding, host
            )
            assert (
                reserved.confirmation == "pending"
                and reserved.refusal == "host_clock_bound_unavailable"
            )
            assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
            calls = len(host.calls)
            assert (
                operations.apply_pending(
                    authenticated(owner),
                    store.key,
                    "withdraw",
                    "first-ack",
                    first_binding,
                    host,
                    retry=True,
                )
                == reserved
            )
            assert len(host.calls) == calls and not host.inspection_calls
            store.project_clock_bound_us = 0
        else:
            assert (
                operations.apply_pending(
                    authenticated(owner), store.key, "withdraw", "first-ack", first_binding, host
                )
                is None
            )
        host.mode = "normal"
        proof_binding = renewal_binding if applied_renewal else original_binding
        inspections = host.provider.inspections
        observed = host.provider.inspect(
            proof_binding.change.launch, proof_binding.change.destination
        )
        assert host.provider.inspections == inspections + 1
        proof = TrustedRevokeEvidence(store.record.revision, "withdraw", proof_binding, observed)
        corrected = replace(
            command(store, owner, "recover_revoke", "recovery"),
            expected_pending_operation="withdraw",
            expected_provider_version=observed.grant.version,
        )
        if approved_renewal:
            bad_proofs = [
                (replace(proof, revision=proof.revision - 1), "stale_recovery"),
                (
                    replace(
                        proof,
                        approval=replace(
                            proof.approval,
                            intent=replace(proof.approval.intent, operation_id="unrelated"),
                        ),
                    ),
                    "unrelated_recovery",
                ),
            ]
            if phase.startswith("successive"):
                bad_proofs.append(
                    (
                        replace(proof, approval=older_binding, observation=older_observed),
                        "unrelated_recovery",
                    )
                )
            for bad, reason in bad_proofs:
                before = (
                    store.record,
                    dict(store.receipts),
                    list(store.audit),
                    store.commit_calls,
                    list(host.calls),
                )
                lookups = len(store.lookups)
                with pytest.raises(GrantOperationError, match=reason):
                    operations.execute(authenticated(owner), corrected, recovery=bad)
                assert len(store.lookups) == lookups + 1
                assert (
                    store.record,
                    store.receipts,
                    store.audit,
                    store.commit_calls,
                    host.calls,
                ) == before
        lookups, commits, inspections = (
            len(store.lookups),
            store.commit_calls,
            host.provider.inspections,
        )
        operations.execute(authenticated(owner), corrected, recovery=proof)
        assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
        assert host.provider.inspections == inspections
        assert store.record.intent.request_id == proof_binding.intent.request_id
        operation_id = "recovery"
    binding = binding_for(store, host)
    closed = operations.apply_pending(
        authenticated(owner), store.key, operation_id, "closed", binding, host
    )
    assert closed.status == "revoked" and closed.confirmation == "confirmed"
    assert store.record.last_acknowledged_version == expected_closed_version
    removed = host.provider.inspect(binding.change.launch, binding.change.destination)
    assert removed.grant.expires_at is None and removed.remaining_access == "none"
    assert removed.grant.version == expected_closed_version
    assert removed.affected_traffic_stopped
    assert operations.inspect(
        authenticated(owner), store.key, binding, removed
    ).revocation_complete
    before = (store.record, store.commit_calls, list(store.audit), list(host.calls))
    assert operations.execute(authenticated(owner), revoke).status == "revoking"
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, operation_id, "closed", binding, host
        )
        == closed
    )
    if denied:
        assert operations.execute(authenticated(reviewer), denial) == denied_receipt
    with pytest.raises(GrantOperationError, match="terminal_grant"):
        operations.execute(authenticated(owner), command(store, owner, "revoke", "again"))
    assert (store.record, store.commit_calls, store.audit, host.calls) == before
    assert len(host.calls) == calls_before_withdrawal + (
        2 if phase == "recovery" or approved_renewal else 1
    )
    assert store.record.first_requested_at == original.first_requested_at
    assert store.record.request_ids == original.request_ids | {renewal.request_id}
    assert store.record.approval_intent == expected_approval
    assert store.record.last_acknowledged_approval == original.latest
    assert store.record.last_acknowledged_intent == original.intent
    assert original_binding.change.expires_at == (
        111.0 if phase.startswith("successive") else 110.0
    )


@pytest.mark.parametrize("applied", [False, True])
def test_unconfirmed_grant_cannot_enter_renewal(scenario, applied):
    store, operations, request, host, _ = scenario
    reviewer, _, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    if applied:
        host.provider.change(binding.change)
    before = (store.record, store.commit_calls, list(store.audit))
    renewal = replace(request, request_id="renewal", previous_request_id=request.request_id)
    with pytest.raises(GrantOperationError, match="terminal_or_pending"):
        operations.execute(
            authenticated(store.current.requester),
            command(store, store.current.requester, "request", "renewal", renewal),
        )
    with pytest.raises(GrantOperationError, match="already_decided"):
        operations.execute(authenticated(reviewer), command(store, reviewer, "deny", "denial"))
    observed = host.provider.inspect(binding.change.launch, binding.change.destination)
    assert not operations.inspect(authenticated(reviewer), store.key, binding, observed).effective
    assert (store.record, store.commit_calls, store.audit) == before and not host.calls


@pytest.mark.parametrize("independent", [False, True])
def test_revocation_has_separate_capacity_and_requires_closure(scenario, independent):
    store, operations, _, host, owner = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    operations.apply_pending(
        authenticated(reviewer), store.key, approval.operation_id, "ack-op", binding, host
    )
    revoke = command(store, owner, "revoke", "revoke-op")
    operations.execute(authenticated(owner), revoke)
    assert operations.execute(authenticated(owner), revoke).status == "revoking"
    binding = binding_for(store, host)
    host.provider.live_streams = True
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "revoke-op", "revoke-ack", binding, host
        )
        is None
    )
    if independent:
        host.provider.independent = True
        host.provider.independent_deadline = 101.0
        assert (
            operations.apply_pending(
                authenticated(owner), store.key, "revoke-op", "revoke-ack", binding, host
            )
            is None
        )
        assert "revoke-ack" not in store.receipts and store.record.status == "revoking"
        host.provider.independent_deadline = None
    else:
        host.provider.live_streams = False
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "revoke-op", "revoke-ack", binding, host
        ).status
        == "revoked"
    )
    observation = host.provider.inspect(binding.change.launch, binding.change.destination)
    assert operations.inspect(
        authenticated(owner), store.key, binding, observation
    ).revocation_complete
    assert store.record.status == "revoked"
    with pytest.raises(GrantOperationError, match="terminal_or_pending"):
        operations.execute(
            authenticated(store.current.requester),
            command(
                store,
                store.current.requester,
                "request",
                "reopen",
                replace(store.record.request, request_id="new"),
            ),
        )


@pytest.mark.parametrize(
    "fault",
    [
        "missing_level",
        "unknown_level",
        "missing_project",
        "other_project",
        "missing_generation",
        "missing_account",
        "reviewer_bound",
    ],
)
def test_unverifiable_inputs_fail_closed(scenario, fault):
    store, operations, request, host, _ = scenario
    actor = store.current.requester
    if fault in ("missing_level", "unknown_level"):
        actor = replace(
            actor, caller=replace(actor.caller, level=None if fault == "missing_level" else 999)
        )
    elif fault in ("missing_project", "other_project"):
        actor = replace(
            actor,
            caller=replace(
                actor.caller,
                project=replace(
                    actor.caller.project, id="" if fault == "missing_project" else "other"
                ),
            ),
        )
    elif fault == "missing_generation":
        store.destination = None
    elif fault == "missing_account":
        store.generations.clear()
    else:
        store.current = replace(store.current, reviewers=store.current.reviewers * 7)
    with pytest.raises(GrantOperationError):
        operations.execute(
            authenticated(actor), command(store, actor, "request", "request-op", request)
        )
    assert store.record is None and not store.receipts and not host.calls


@pytest.mark.parametrize(
    "recover", [False, True], ids=["acknowledged_history", "pending_approval_recovery"]
)
def test_32_requests_keep_history_and_reserve_revoke_and_ack(scenario, recover):
    store, operations, request, host, owner = scenario
    store.current = replace(
        store.current, limits=replace(store.current.limits, max_duration=timedelta(seconds=60))
    )
    requester, reviewer = store.current.requester, store.current.reviewers[0]
    first_requested_at = request.requested_at
    for index in range(MAX_REQUEST_IDS):
        if index:
            store.current = replace(
                store.current, now=store.current.now + timedelta(milliseconds=100)
            )
            request = replace(
                request,
                request_id=f"request-{index + 1}",
                previous_request_id=request.request_id,
                requested_at=store.current.now,
                expires_at=request.expires_at + timedelta(milliseconds=500),
                expected_version=store.record.last_acknowledged_version,
            )
        operations.execute(
            authenticated(requester),
            command(store, requester, "request", f"request-op-{index}", request),
        )
        assert store.record.status == "requested"
        operations.execute(
            authenticated(reviewer), command(store, reviewer, "approve", f"approve-op-{index}")
        )
        binding = binding_for(store, host, 110.0 + index * 0.5)
        if recover and index == MAX_REQUEST_IDS - 1:
            host.provider.change(binding.change)
        else:
            operations.apply_pending(
                authenticated(reviewer),
                store.key,
                f"approve-op-{index}",
                f"ack-op-{index}",
                binding,
                host,
            )
        assert store.record.first_requested_at == first_requested_at
        assert len(store.record.request_ids) == index + 1
    before = (store.record, dict(store.receipts), list(store.audit), list(host.calls))
    for request_id in ("request-33", "request-1"):
        overflow = replace(
            request,
            request_id=request_id,
            previous_request_id=request.request_id,
            expected_version=store.record.last_acknowledged_version,
            expires_at=request.expires_at + timedelta(seconds=1),
        )
        # An unacknowledged final approval tests pending admission, not history.
        reason = (
            "terminal_or_pending"
            if recover
            else ("request_history_full" if request_id == "request-33" else "used_request_id")
        )
        with pytest.raises(GrantOperationError, match=reason):
            operations.execute(
                authenticated(requester),
                command(store, requester, "request", f"overflow-{request_id}", overflow),
            )
    assert (store.record, store.receipts, store.audit, host.calls) == before
    operations.execute(authenticated(owner), command(store, owner, "revoke", "revoke-op"))
    if recover:
        assert (
            operations.apply_pending(
                authenticated(owner), store.key, "revoke-op", "ack", binding_for(store, host), host
            )
            is None
        )
        observed = host.provider.inspect(binding.change.launch, binding.change.destination)
        proof = TrustedRevokeEvidence(store.record.revision, "revoke-op", binding, observed)
        corrected = replace(
            command(store, owner, "recover_revoke", "recovery"),
            expected_pending_operation="revoke-op",
            expected_provider_version=observed.grant.version,
        )
        operations.execute(authenticated(owner), corrected, recovery=proof)
    operations.apply_pending(
        authenticated(owner),
        store.key,
        "recovery" if recover else "revoke-op",
        "revoke-ack",
        binding_for(store, host),
        host,
    )
    assert store.record.status == "revoked"
    assert len(store.record.request_ids) == 32
    assert len(store.audit) == len(store.receipts) == 3 * MAX_REQUEST_IDS + 2


def test_same_operation_race_returns_one_outcome(scenario):
    store, operations, request, _, _ = scenario
    requester = store.current.requester
    candidate = command(store, requester, "request", "same-op", request)
    barrier = Barrier(2)
    store.before_commit = lambda: barrier.wait(timeout=5)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: operations.execute(authenticated(requester), candidate), range(2))
        )
    assert results[0] == results[1]
    assert len(store.audit) == len(store.receipts) == 1


def test_no_send_before_commit_or_after_authority_loss(scenario):
    store, operations, request, host, _ = scenario
    requester, reviewer = store.current.requester, store.current.reviewers[0]
    with pytest.raises(GrantOperationError, match="uncommitted_intent"):
        operations.apply_pending(
            authenticated(reviewer), store.key, "approve-op", "ack-op", None, host
        )
    operations.execute(
        authenticated(requester), command(store, requester, "request", "request-op", request)
    )
    with pytest.raises(GrantOperationError, match="uncommitted_intent"):
        operations.apply_pending(
            authenticated(reviewer), store.key, "approve-op", "ack-op", None, host
        )
    approval = command(store, reviewer, "approve", "approve-op")
    operations.execute(authenticated(reviewer), approval)
    binding = binding_for(store, host)
    store.generations[reviewer.key.principal_id] = "revoked"
    with pytest.raises(GrantOperationError, match="stale_account"):
        operations.execute(authenticated(reviewer), approval)
    with pytest.raises(GrantOperationError, match="stale_account"):
        operations.apply_pending(
            authenticated(reviewer), store.key, "approve-op", "ack-op", binding, host
        )
    assert not host.calls and len(store.audit) == 2


def test_expired_lineage_never_renews_but_owner_can_revoke(scenario):
    store, operations, request, host, owner = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    operations.apply_pending(
        authenticated(reviewer),
        store.key,
        approval.operation_id,
        "ack",
        binding_for(store, host),
        host,
    )
    store.current = replace(store.current, now=request.expires_at)
    renewal = replace(
        request,
        request_id="new",
        previous_request_id=request.request_id,
        requested_at=store.current.now,
        expires_at=store.current.now + timedelta(seconds=1),
        expected_version=store.record.last_acknowledged_version,
    )
    requester = store.current.requester
    with pytest.raises(GrantOperationError, match="expired_lineage"):
        operations.execute(
            authenticated(requester), command(store, requester, "request", "renew", renewal)
        )
    assert (
        operations.execute(authenticated(owner), command(store, owner, "revoke", "revoke")).status
        == "revoking"
    )


def test_owner_can_revoke_when_original_requester_lost_permission(scenario):
    store, operations, _, _, owner = scenario
    request_and_approve(scenario)
    requester = store.current.requester
    store.current = replace(
        store.current,
        requester=replace(requester, caller=replace(requester.caller, level=LEVEL_READ)),
    )
    assert not operations.inspect(authenticated(owner), store.key).authorized
    assert (
        operations.execute(authenticated(owner), command(store, owner, "revoke", "revoke")).status
        == "revoking"
    )


def test_workspace_scope_and_direct_ack_are_refused(scenario):
    store, operations, request, host, _ = scenario
    actor = store.current.requester
    candidate = command(store, actor, "request", "request-op", request)
    with pytest.raises(GrantOperationError, match="workspace_mismatch"):
        operations.execute(replace(authenticated(actor), workspace_id=1), candidate)
    with pytest.raises(GrantOperationError, match="invalid_action"):
        operations.execute(authenticated(actor), replace(candidate, action="ack"))
    assert not store.receipts and not host.calls


def test_acknowledgement_rechecks_authority_after_host_call(scenario, monkeypatch):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    original = host.apply_sandbox_network_change

    def lose_authority(intent, bound):
        observed = original(intent, bound)
        store.current = replace(store.current, eligible_reviewer_ids=frozenset())
        return observed

    monkeypatch.setattr(host, "apply_sandbox_network_change", lose_authority)
    with pytest.raises(GrantOperationError, match="authority_lost"):
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
        )
    assert len(host.calls) == 1 and len(store.audit) == 2
    assert store.record.pending_operation == approval.operation_id


def test_replacement_host_generation_cannot_confirm(scenario):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    host.provider = GrantProvider(host.provider.launch, host.provider.destination)
    assert (
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
        )
        is None
    )
    assert len(store.audit) == 2 and store.record.pending_operation == approval.operation_id


def test_unapproved_request_can_be_revoked_and_confirmed(scenario):
    store, operations, request, host, owner = scenario
    requester = store.current.requester
    operations.execute(
        authenticated(requester), command(store, requester, "request", "request-op", request)
    )
    operations.execute(authenticated(owner), command(store, owner, "revoke", "revoke"))
    binding = binding_for(store, host)
    operations.apply_pending(authenticated(owner), store.key, "revoke", "ack", binding, host)
    observed = host.provider.inspect(binding.change.launch, binding.change.destination)
    result = operations.inspect(authenticated(owner), store.key, binding, observed)
    assert result.revocation_complete and not result.effective and not result.authorized


@pytest.mark.parametrize("deadline", [105.0, 110.0], ids=["capped", "original"])
def test_recovery_of_host_v1_project_v0_withdrawal(scenario, deadline):
    store, operations, _, host, owner = scenario
    request_and_approve(scenario)
    approval_binding = binding_for(store, host, deadline)
    if deadline == 105.0:
        approval_binding = replace(
            approval_binding, bound_expires_at=store.current.now + timedelta(seconds=5)
        )
    host.provider.change(approval_binding.change)
    assert store.current.provider.version == 0
    operations.execute(authenticated(owner), command(store, owner, "revoke", "stale-revoke"))
    stale_binding = binding_for(store, host)
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "stale-revoke", "stale-ack", stale_binding, host
        )
        is None
    )
    assert store.current.provider.version == 0 and store.record.status == "revoking"
    corrected = command(store, owner, "revoke", "corrected-revoke")
    observed = host.provider.inspect(
        approval_binding.change.launch, approval_binding.change.destination
    )
    proof = TrustedRevokeEvidence(
        store.record.revision, store.record.pending_operation, approval_binding, observed
    )
    corrected = replace(
        corrected,
        action="recover_revoke",
        expected_pending_operation="stale-revoke",
        expected_provider_version=1,
    )
    lookups, commits = len(store.lookups), store.commit_calls
    assert operations.execute(authenticated(owner), corrected, recovery=proof).status == "revoking"
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
    assert store.record.intent.expected_version == 1
    assert store.record.pending_operation == "corrected-revoke"
    assert "stale-revoke" in store.receipts and "stale-ack" not in store.receipts
    ids = store.record.request_ids
    with pytest.raises(GrantOperationError, match="terminal_or_pending"):
        operations.execute(
            authenticated(store.current.requester),
            command(
                store,
                store.current.requester,
                "request",
                "new-request",
                replace(
                    store.record.request,
                    request_id="new",
                    previous_request_id=store.record.request.request_id,
                ),
            ),
        )
    assert store.record.request_ids == ids
    lookups, commits = len(store.lookups), store.commit_calls
    again = replace(
        corrected,
        operation_id="another-correction",
        expected_revision=store.record.revision,
        expected_pending_operation=store.record.pending_operation,
    )
    with pytest.raises(GrantOperationError, match="stale_recovery"):
        operations.execute(authenticated(owner), again, recovery=proof)
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits
    assert (
        operations.apply_pending(
            authenticated(owner),
            store.key,
            "stale-revoke",
            "stale-ack",
            stale_binding,
            host,
            retry=True,
        )
        is None
    )
    assert host.calls == [stale_binding.change]
    corrected_binding = binding_for(store, host)
    host.mode = "timeout_after"
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "corrected-revoke", "ack", corrected_binding, host
        )
        is None
    )
    assert store.record.status == "revoking"
    pending = operations.inspect(authenticated(owner), store.key)
    assert pending.confirmation == "pending" and not pending.revocation_complete
    raw = host.provider.inspect(
        corrected_binding.change.launch, corrected_binding.change.destination
    )
    pending = operations.inspect(authenticated(owner), store.key, corrected_binding, raw)
    assert pending.confirmation == "pending" and not pending.revocation_complete
    host.mode = "normal"
    assert (
        operations.apply_pending(
            authenticated(owner),
            store.key,
            "corrected-revoke",
            "ack",
            corrected_binding,
            host,
            retry=True,
        ).status
        == "revoked"
    )
    assert host.calls == [stale_binding.change, corrected_binding.change]
    observed = host.provider.inspect(
        corrected_binding.change.launch, corrected_binding.change.destination
    )
    final = operations.inspect(authenticated(owner), store.key, corrected_binding, observed)
    assert final.confirmation == "confirmed" and final.revocation_complete and not final.effective


@pytest.mark.parametrize("deadline", [105.0, 110.0], ids=["capped", "original"])
def test_unacknowledged_provider_grant_never_reports_effective(scenario, deadline):
    store, operations, _, host, _ = scenario
    reviewer, _, _ = request_and_approve(scenario)
    binding = binding_for(store, host, deadline)
    if deadline == 105.0:
        binding = replace(binding, bound_expires_at=store.current.now + timedelta(seconds=5))
    observed = host.provider.change(binding.change)
    assert store.record.pending_operation is not None
    result = operations.inspect(authenticated(reviewer), store.key, binding, observed)
    assert not result.effective and not result.provider_enforced


@pytest.fixture
def pending_recovery(scenario):
    store, operations, _, host, owner = scenario
    request_and_approve(scenario)
    approval = binding_for(store, host)
    host.provider.change(approval.change)
    operations.execute(authenticated(owner), command(store, owner, "revoke", "withdraw"))
    observed = host.provider.inspect(approval.change.launch, approval.change.destination)
    proof = TrustedRevokeEvidence(store.record.revision, "withdraw", approval, observed)
    corrected = replace(
        command(store, owner, "recover_revoke", "recovery"),
        expected_pending_operation="withdraw",
        expected_provider_version=1,
    )
    return corrected, proof


def test_public_execution_refuses_portable_recovery_evidence(scenario, pending_recovery):
    store, operations, _, host, owner = scenario
    corrected, proof = pending_recovery
    portable = _VerifiedRevokeEvidence(
        proof.revision,
        proof.pending_operation,
        proof.approval.intent,
        proof.observation.grant.version,
        store.record,
        store.project_clock_bound_us,
        lambda: pytest.fail("caller-supplied proof was consumed"),
    )
    before = store.record, dict(store.receipts), list(store.audit), store.commit_calls
    lookups = len(store.lookups)
    with pytest.raises(GrantOperationError, match=r"^unverified_recovery$"):
        operations.execute(authenticated(owner), corrected, recovery=portable)
    assert (store.record, store.receipts, store.audit, store.commit_calls) == before
    assert len(store.lookups) == lookups and not host.calls


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "grant",
        "launch",
        "generation",
        "destination",
        "revision",
        "pending",
        "version",
        "newer_project",
        "unknown",
        "command_deadline",
        "closed_replay",
    ],
)
def test_recovery_refuses_missing_stale_or_unrelated_evidence(scenario, pending_recovery, fault):
    store, operations, _, host, owner = scenario
    corrected, proof = pending_recovery
    if fault == "missing":
        proof = None
    elif fault == "grant":
        intent = replace(proof.approval.intent, key=replace(store.key, grant_id="other"))
        proof = replace(proof, approval=replace(proof.approval, intent=intent))
    elif fault == "launch":
        proof = replace(
            proof,
            observation=replace(
                proof.observation, launch=replace(proof.observation.launch, runner_id="other")
            ),
        )
    elif fault == "generation":
        proof = replace(
            proof,
            observation=replace(
                proof.observation, grant=replace(proof.observation.grant, generation=object())
            ),
        )
    elif fault == "destination":
        proof = replace(proof, observation=replace(proof.observation, destination=TCP))
    elif fault == "revision":
        proof = replace(proof, revision=proof.revision - 1)
    elif fault == "pending":
        corrected = replace(corrected, expected_pending_operation="old")
    elif fault == "version":
        corrected = replace(corrected, expected_provider_version=0)
    elif fault == "newer_project":
        store.record = replace(store.record, last_acknowledged_version=2)
    elif fault == "unknown":
        proof = replace(proof, observation=replace(proof.observation, remaining_access="unknown"))
    elif fault == "command_deadline":
        proof = replace(
            proof,
            approval=replace(
                proof.approval, change=replace(proof.approval.change, expires_at=111.0)
            ),
        )
    else:
        proof = replace(
            proof,
            observation=replace(
                proof.observation, grant=replace(proof.observation.grant, version=2, closed=True)
            ),
        )
    before = (store.record, dict(store.receipts), list(store.audit), list(host.calls))
    lookups, commits = len(store.lookups), store.commit_calls
    with pytest.raises(GrantOperationError):
        operations.execute(authenticated(owner), corrected, recovery=proof)
    assert (store.record, store.receipts, store.audit, host.calls) == before
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits


def test_recovery_store_conflict_has_one_lookup(scenario, pending_recovery):
    """A refused conditional write consumes one lookup and cannot send or leave a receipt."""
    store, operations, _, host, owner = scenario
    corrected, proof = pending_recovery

    def conflict():
        store.before_commit = None
        store.current = replace(
            store.current, limits=replace(store.current.limits, revision="new")
        )

    store.before_commit = conflict
    before = (store.record, dict(store.receipts), list(store.audit))
    lookups, commits = len(store.lookups), store.commit_calls
    with pytest.raises(GrantOperationError, match="conditional_conflict"):
        operations.execute(authenticated(owner), corrected, recovery=proof)
    assert (store.record, store.receipts, store.audit) == before and not host.calls
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1


def test_competing_corrections_fence_revision_and_pending_operation(scenario, pending_recovery):
    store, operations, _, host, owner = scenario
    corrected, proof = pending_recovery
    before = (len(store.receipts), len(store.audit), len(store.lookups), store.commit_calls)
    barrier = Barrier(2)
    store.before_commit = lambda: barrier.wait(timeout=5)

    def correct(operation_id):
        try:
            return operations.execute(
                authenticated(owner), replace(corrected, operation_id=operation_id), recovery=proof
            )
        except GrantOperationError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(correct, ("first", "second")))
    assert sum(result == "conditional_conflict" for result in results) == 1
    assert len(store.receipts) == before[0] + 1 and len(store.audit) == before[1] + 1
    assert len(store.lookups) == before[2] + 2 and store.commit_calls == before[3] + 2
    winner = store.receipts[store.record.pending_operation]
    assert operations.execute(authenticated(owner), winner.command) == winner
    assert store.record.intent.expected_version == 1 and not host.calls


def test_ambiguous_correction_needs_fresh_explicit_authorization(scenario, pending_recovery):
    store, operations, _, host, owner = scenario
    corrected, proof = pending_recovery
    operations.execute(authenticated(owner), corrected, recovery=proof)
    first_binding = binding_for(store, host)
    host.mode = "timeout_before"
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "recovery", "first-ack", first_binding, host
        )
        is None
    )
    host.mode = "normal"
    assert (
        operations.apply_pending(
            authenticated(owner),
            store.key,
            "recovery",
            "first-ack",
            first_binding,
            host,
            retry=True,
        )
        is None
    )
    assert host.calls == [first_binding.change]
    observed = host.provider.inspect(
        proof.approval.change.launch, proof.approval.change.destination
    )
    fresh = TrustedRevokeEvidence(store.record.revision, "recovery", proof.approval, observed)
    second = replace(
        command(store, owner, "recover_revoke", "second"),
        expected_pending_operation="recovery",
        expected_provider_version=1,
    )
    lookups, commits = len(store.lookups), store.commit_calls
    operations.execute(authenticated(owner), second, recovery=fresh)
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
    assert store.record.intent.expected_version == first_binding.intent.expected_version == 1
    assert store.record.intent.operation_id == "second"
    assert (
        operations.apply_pending(
            authenticated(owner),
            store.key,
            "recovery",
            "late-ack",
            first_binding,
            host,
            retry=True,
        )
        is None
    )
    assert "late-ack" not in store.receipts and host.calls == [first_binding.change]
    second_binding = binding_for(store, host)
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "second", "second-ack", second_binding, host
        ).status
        == "revoked"
    )
    assert "recovery" in store.receipts and "second" in store.receipts


@pytest.mark.parametrize("phase", ["reply", "commit"])
def test_late_approval_proof_cannot_ack_new_withdrawal(scenario, monkeypatch, phase):
    store, operations, _, host, owner = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    apply = host.apply_sandbox_network_change

    observations = []

    def withdraw(observed):
        store.before_commit = None
        operations.execute(authenticated(owner), command(store, owner, "revoke", "withdraw"))
        proof = TrustedRevokeEvidence(store.record.revision, "withdraw", binding, observed)
        corrected = replace(
            command(store, owner, "recover_revoke", "recovery"),
            expected_pending_operation="withdraw",
            expected_provider_version=1,
        )
        operations.execute(authenticated(owner), corrected, recovery=proof)

    def withdraw_before_reply(intent, bound):
        observed = apply(intent, bound)
        observations.append(observed)
        if phase == "reply":
            withdraw(observed)
        return observed

    monkeypatch.setattr(host, "apply_sandbox_network_change", withdraw_before_reply)
    if phase == "commit":
        store.before_commit = lambda: withdraw(observations[0])
        with pytest.raises(GrantOperationError, match="conditional_conflict"):
            operations.apply_pending(
                authenticated(reviewer),
                store.key,
                approval.operation_id,
                "late-ack",
                binding,
                host,
            )
    else:
        assert (
            operations.apply_pending(
                authenticated(reviewer),
                store.key,
                approval.operation_id,
                "late-ack",
                binding,
                host,
            )
            is None
        )
    assert "late-ack" not in store.receipts and store.record.pending_operation == "recovery"
    observed = host.provider.inspect(binding.change.launch, binding.change.destination)
    status = operations.inspect(authenticated(owner), store.key, binding, observed)
    assert (
        status.confirmation == "unknown"
        and not status.effective
        and not status.revocation_complete
    )


@pytest.mark.parametrize("deadline", [None, 5, 31], ids=["missing", "capped", "extended"])
def test_capped_or_unbound_deadline_cannot_ack_longer_approval(scenario, deadline):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host, 105.0 if deadline == 5 else 110.0)
    binding = replace(
        binding,
        bound_expires_at=(
            None if deadline is None else store.current.now + timedelta(seconds=deadline)
        ),
    )
    observed = host.provider.change(binding.change)
    reason = {None: "unverified_expiry", 5: "expiry_outside_tolerance", 31: "expiry_overrun"}[
        deadline
    ]
    with pytest.raises(GrantOperationError, match=reason):
        operations.apply_pending(
            authenticated(reviewer),
            store.key,
            approval.operation_id,
            "ack",
            binding,
            host,
            retry=True,
        )
    result = operations.inspect(authenticated(reviewer), store.key, binding, observed)
    assert result.confirmation == "pending" and not result.effective
    assert "ack" not in store.receipts and not host.calls and not host.inspection_calls
    assert (
        host.provider.inspect(binding.change.launch, binding.change.destination).grant.expires_at
        == binding.change.expires_at
    )


def test_confirmation_does_not_need_live_provider_version(scenario):
    store, operations, _, host, owner = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    receipt = operations.apply_pending(
        authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
    )
    assert receipt is not None
    assert store.current.provider.version == 0
    assert store.record.pending_operation is None and store.record.last_acknowledged_version == 1
    operations.execute(authenticated(owner), command(store, owner, "revoke", "withdraw"))
    assert (
        store.record.intent.expected_version == store.record.intent.last_acknowledged_version == 1
    )


@pytest.mark.parametrize("nominal_shortening_us", [1, 2])
def test_bounded_shorter_confirmation_stores_actual_expiry(scenario, nominal_shortening_us):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    approved = binding.intent.expires_at
    binding = replace(
        binding,
        bound_expires_at=approved - timedelta(microseconds=nominal_shortening_us),
        host_clock_bound_us=1,
    )
    receipt = operations.apply_pending(
        authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
    )
    actual = approved - timedelta(microseconds=nominal_shortening_us + 1)
    assert receipt.actual_expires_at == store.record.actual_expires_at == actual
    assert store.record.intent.expires_at == approved
    observed = host.provider.inspect(binding.change.launch, binding.change.destination)
    result = operations.inspect(authenticated(reviewer), store.key, binding, observed)
    assert result.effective and result.actual_expires_at == actual
    before = (store.record, store.commit_calls, len(host.calls))
    assert (
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
        )
        == receipt
    )
    assert (store.record, store.commit_calls, len(host.calls)) == before


def test_old_missing_clock_trust_refuses_before_dispatch(scenario):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    known = binding_for(store, host)
    old = TrustedHostBinding(known.intent, known.change, known.bound_expires_at)
    before = (store.record, dict(store.receipts), list(store.audit), store.commit_calls)
    lookups = len(store.lookups)
    with pytest.raises(GrantOperationError, match=r"^host_clock_bound_unavailable$") as refused:
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", old, host
        )
    assert not refused.value.may_have_applied
    assert (store.record, store.receipts, store.audit, store.commit_calls) == before
    assert len(store.lookups) == lookups + 1
    assert not host.calls and not host.inspection_calls


@pytest.mark.parametrize(
    "mode,host_bound,project_bound",
    [
        ("normal", None, 0),
        ("timeout_before", None, 0),
        ("timeout_after", None, 0),
        ("unimplemented", None, 0),
        ("normal", 0, None),
    ],
)
def test_withdrawal_without_utc_trust_keeps_pending_receipt(
    scenario, host_bound, project_bound, mode
):
    store, operations, _, host, owner = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    original = binding_for(store, host)
    operations.apply_pending(
        authenticated(reviewer), store.key, approval.operation_id, "approval-ack", original, host
    )
    approved_deadline = original.change.expires_at
    store.project_clock_bound_us = project_bound
    operations.execute(authenticated(owner), command(store, owner, "revoke", "withdraw"))
    binding = replace(binding_for(store, host), host_clock_bound_us=host_bound)
    host.mode = mode
    lookups, commits = len(store.lookups), store.commit_calls
    receipt = operations.apply_pending(
        authenticated(owner), store.key, "withdraw", "ack", binding, host
    )
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
    assert receipt.confirmation == "pending" and receipt.may_have_applied
    assert receipt.refusal == (
        "host_clock_bound_unavailable" if host_bound is None else "project_clock_bound_unavailable"
    )
    assert store.record.pending_operation == "withdraw" and store.record.status == "revoking"
    assert store.record.last_acknowledged_version == 1
    assert original.change.expires_at == approved_deadline
    result = operations.inspect(
        authenticated(owner),
        store.key,
        binding,
        host.provider.inspect(binding.change.launch, binding.change.destination),
    )
    expected = "unknown" if mode in ("timeout_before", "unimplemented") else "pending"
    assert (
        result.confirmation == expected and not result.effective and not result.revocation_complete
    )
    assert operations.inspect(authenticated(owner), store.key).confirmation == "pending"
    if mode in ("timeout_before", "unimplemented"):
        assert (
            host.provider.inspect(
                binding.change.launch, binding.change.destination
            ).grant.expires_at
            == approved_deadline
        )
    before = (store.record, len(host.calls), store.commit_calls)
    assert (
        operations.apply_pending(
            authenticated(owner), store.key, "withdraw", "ack", binding, host, retry=True
        )
        == receipt
    )
    with pytest.raises(GrantOperationError, match="withdrawal_required"):
        operations.apply_pending(
            authenticated(owner), store.key, "withdraw", "another-ack", binding, host
        )
    assert (store.record, len(host.calls), store.commit_calls) == before
    assert host.calls == [original.change, binding.change]
    assert not host.inspection_calls


@pytest.mark.parametrize(
    "host_bound,project_bound,earliest,latest,reason,actual_us",
    [
        (0, 0, 10_000_000, 10_000_000, None, 10_000_000),
        (0, 0, 9_999_999, 9_999_999, None, 9_999_999),
        (0, 0, 9_999_998, 10_000_000, "expiry_outside_tolerance", 9_999_998),
        (1, 2, 9_999_995, 10_000_000, None, 9_999_995),
        (1, 2, 9_999_994, 10_000_000, None, 9_999_994),
        (1, 2, 9_999_993, 10_000_000, None, 9_999_993),
        (1, 2, 9_999_992, 10_000_000, "expiry_outside_tolerance", 9_999_992),
        (1_000_000, 1_000_000, 8_000_000, 10_000_000, None, 8_000_000),
        (1_000_000, 1_000_000, 7_999_999, 10_000_000, "expiry_outside_tolerance", 7_999_999),
        (1, 0, Decimal("9999999.9"), 10_000_000, None, 9_999_999),
        (0, 0, 10_000_000, Decimal("10000000.1"), "expiry_overrun", 10_000_000),
        (1, 0, 10_000_001, 10_000_001, "expiry_overrun", 10_000_001),
        (None, 0, 10_000_000, 10_000_000, "host_clock_bound_unavailable", None),
        (0, None, 10_000_000, 10_000_000, "project_clock_bound_unavailable", None),
        (-1, 0, 10_000_000, 10_000_000, "invalid_clock_bound", None),
        (0, True, 10_000_000, 10_000_000, "invalid_clock_bound", None),
        (0.5, 0, 10_000_000, 10_000_000, "invalid_clock_bound", None),
        (0, 0, None, None, "unverified_expiry", None),
        (0, 0, Decimal("NaN"), 10_000_000, "unverified_expiry", None),
        (0, 0, 10_000_000, Decimal("Infinity"), "unverified_expiry", None),
        (0, 0, 10_000_000, 9_999_999, "unverified_expiry", None),
    ],
)
def test_pure_expiry_comparison(host_bound, project_bound, earliest, latest, reason, actual_us):
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    result = compare_grant_expiry(
        epoch + timedelta(seconds=10),
        earliest,
        latest,
        epoch,
        host_clock_bound_us=host_bound,
        project_clock_bound_us=project_bound,
    )
    assert result.refusal == reason
    assert result.actual_expires_at == (
        None if actual_us is None else epoch + timedelta(microseconds=actual_us)
    )


@pytest.mark.parametrize(
    "host_bound,project_bound,shortening,upper_delta,refusal",
    [
        (250_000, 0, 500_001, 0, None),
        (250_000, 0, 500_002, 0, "expiry_outside_tolerance"),
        (125_000, 125_000, 500_001, 0, None),
        (1_000_000, 0, 2_000_000, 0, None),
        (1_000_000, 0, 2_000_001, 0, "expiry_outside_tolerance"),
        (1_000_000, 500_000, 2_000_001, 0, "expiry_outside_tolerance"),
        (250_000, 0, 500_001, 1, "expiry_overrun"),
    ],
)
def test_shared_expiry_comparison_has_one_total_rounding_allowance(
    host_bound, project_bound, shortening, upper_delta, refusal
):
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    approved = epoch + timedelta(seconds=30.1)
    approved_us = 30_100_000
    compared = compare_grant_expiry(
        approved,
        approved_us - shortening,
        approved_us + upper_delta,
        epoch,
        host_clock_bound_us=host_bound,
        project_clock_bound_us=project_bound,
    )
    assert compared.refusal == refusal
    assert compared.actual_expires_at == approved - timedelta(microseconds=shortening)


@pytest.mark.parametrize("after_expiry", [False, True])
def test_expiry_comparison_requires_still_live_conservative_expiry(after_expiry):
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    result = compare_grant_expiry(
        epoch + timedelta(seconds=10),
        9_999_999,
        10_000_000,
        epoch + timedelta(microseconds=9_999_999 + int(after_expiry)),
        host_clock_bound_us=1,
        project_clock_bound_us=0,
    )
    assert result.refusal == "expired_grant"


@pytest.mark.parametrize("shortening_us", [2, 3, 4])
def test_portable_reply_uses_one_lookup_and_conditional_receipt(scenario, shortening_us):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    intent = store.record.intent
    approved_us = (intent.expires_at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(
        microseconds=1
    )
    reply = portable_confirmation(
        intent, earliest=approved_us - shortening_us, latest=approved_us, host_bound=1
    )
    original_record = store.record
    lookups, commits = len(store.lookups), store.commit_calls
    receipt = operations.confirm(
        authenticated(reviewer), store.key, approval.operation_id, "ack", reply
    )
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
    assert receipt.actual_expires_at == intent.expires_at - timedelta(microseconds=shortening_us)
    assert store.record.intent == intent and not host.calls
    result = operations.inspect(authenticated(reviewer), store.key, reply=reply)
    assert result.effective == (shortening_us <= 3)
    assert result.actual_expires_at == receipt.actual_expires_at
    assert receipt.confirmation == ("confirmed" if shortening_us <= 3 else "pending")
    if shortening_us == 4:
        assert receipt.refusal == "expiry_outside_tolerance" and result.requires_withdrawal
        assert store.record.last_acknowledged_version == 0
        assert result.confirmation == "pending"
    before = (store.record, store.commit_calls)
    assert (
        operations.confirm(
            authenticated(reviewer),
            store.key,
            approval.operation_id,
            "ack",
            reply,
            expected_record=original_record,
            attempt_is_current=lambda: False,
        )
        == receipt
    )
    assert (store.record, store.commit_calls) == before
    for conflict in (
        replace(reply, version=reply.version + 1),
        replace(
            reply, intent=replace(intent, expires_at=intent.expires_at + timedelta(seconds=1))
        ),
        replace(
            reply,
            intent=replace(
                intent,
                destination=replace(
                    intent.destination,
                    host_launch=replace(intent.destination.host_launch, runner_id="other"),
                ),
            ),
        ),
    ):
        with pytest.raises(GrantOperationError, match=r"^conflicting_operation_id$"):
            operations.confirm(
                authenticated(reviewer),
                store.key,
                approval.operation_id,
                "ack",
                conflict,
                expected_record=original_record,
                attempt_is_current=lambda: False,
            )
    assert (store.record, store.commit_calls) == before


@pytest.mark.parametrize(
    "fault,reason",
    [("approval", "authority_lost"), ("permission", "unauthorized"), ("account", "stale_account")],
)
def test_saved_confirmation_rechecks_current_authority(scenario, fault, reason):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    original_record = store.record
    approved_us = (
        original_record.intent.expires_at - datetime(1970, 1, 1, tzinfo=UTC)
    ) // timedelta(microseconds=1)
    reply = portable_confirmation(original_record.intent, earliest=approved_us, latest=approved_us)
    operations.confirm(authenticated(reviewer), store.key, approval.operation_id, "ack", reply)
    if fault == "approval":
        store.current = replace(store.current, eligible_reviewer_ids=frozenset())
    elif fault == "permission":
        store.actors[reviewer.key] = replace(
            reviewer, caller=replace(reviewer.caller, level=LEVEL_READ)
        )
    else:
        store.generations[reviewer.key.principal_id] = "account-2"
    before = store.record, dict(store.receipts), list(store.audit), store.commit_calls
    lookups = len(store.lookups)
    with pytest.raises(GrantOperationError, match=f"^{reason}$"):
        operations.confirm(
            authenticated(reviewer),
            store.key,
            approval.operation_id,
            "ack",
            reply,
            expected_record=original_record,
            attempt_is_current=lambda: False,
        )
    assert (store.record, store.receipts, store.audit, store.commit_calls) == before
    assert len(store.lookups) == lookups + 1 and not host.calls


def test_missing_host_bound_blocks_renewal_dispatch(scenario):
    store, operations, request, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    operations.apply_pending(
        authenticated(reviewer),
        store.key,
        approval.operation_id,
        "ack",
        binding_for(store, host),
        host,
    )
    requester = store.current.requester
    store.current = replace(store.current, now=store.current.now + timedelta(seconds=1))
    renewal = replace(
        request,
        request_id="renew",
        previous_request_id=request.request_id,
        requested_at=store.current.now,
        expires_at=request.expires_at + timedelta(seconds=1),
        expected_version=store.record.last_acknowledged_version,
    )
    operations.execute(
        authenticated(requester), command(store, requester, "request", "renew", renewal)
    )
    operations.execute(
        authenticated(reviewer), command(store, reviewer, "approve", "renew-approval")
    )
    binding = replace(binding_for(store, host), host_clock_bound_us=None)
    before = (store.record, store.commit_calls, len(host.calls))
    with pytest.raises(GrantOperationError, match=r"^host_clock_bound_unavailable$"):
        operations.apply_pending(
            authenticated(reviewer), store.key, "renew-approval", "renew-ack", binding, host
        )
    assert (store.record, store.commit_calls, len(host.calls)) == before
    assert not operations.inspect(authenticated(reviewer), store.key).effective


def test_recovery_without_clock_trust_cannot_acknowledge_replayed_closure(
    scenario, pending_recovery
):
    store, operations, _, host, owner = scenario
    corrected, proof = pending_recovery
    proof = replace(
        proof, approval=replace(proof.approval, host_clock_bound_us=None, bound_expires_at=None)
    )
    store.project_clock_bound_us = None
    original = proof.approval.change
    operations.execute(authenticated(owner), corrected, recovery=proof)
    binding = replace(binding_for(store, host), host_clock_bound_us=None)
    receipt = operations.apply_pending(
        authenticated(owner), store.key, "recovery", "ack", binding, host
    )
    assert receipt.confirmation == "pending" and receipt.refusal == "host_clock_bound_unavailable"
    closed = portable_confirmation(binding.intent, host_bound=0)
    store.project_clock_bound_us = 0
    before = (store.record, dict(store.receipts), store.commit_calls, len(host.calls))
    with pytest.raises(GrantOperationError, match="withdrawal_required"):
        operations.confirm(authenticated(owner), store.key, "recovery", "late-ack", closed)
    assert (store.record, store.receipts, store.commit_calls, len(host.calls)) == before
    assert proof.approval.change == original
    stale = replace(
        corrected,
        operation_id="stale",
        expected_revision=store.record.revision,
        expected_pending_operation="recovery",
    )
    with pytest.raises(GrantOperationError, match="stale_recovery"):
        operations.execute(authenticated(owner), stale, recovery=proof)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("project", "project_clock_bound_unavailable"),
        ("negative", "invalid_clock_bound"),
        ("boolean", "invalid_clock_bound"),
        ("overrun", "expiry_overrun"),
        ("outside", "expiry_outside_tolerance"),
        ("naive", "unverified_expiry"),
    ],
)
def test_local_clock_refusals_precede_mutation(scenario, fault, reason):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    binding = binding_for(store, host)
    if fault == "project":
        store.project_clock_bound_us = None
    elif fault in ("negative", "boolean"):
        binding = replace(binding, host_clock_bound_us=-1 if fault == "negative" else True)
    elif fault == "overrun":
        binding = replace(binding, host_clock_bound_us=1)
    elif fault == "outside":
        binding = replace(
            binding,
            host_clock_bound_us=1,
            bound_expires_at=binding.intent.expires_at - timedelta(microseconds=3),
        )
    else:
        binding = replace(binding, bound_expires_at=binding.intent.expires_at.replace(tzinfo=None))
    before = (store.record, dict(store.receipts), list(store.audit), store.commit_calls)
    lookups = len(store.lookups)
    with pytest.raises(GrantOperationError, match=f"^{reason}$") as refused:
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
        )
    assert not refused.value.may_have_applied
    assert (store.record, store.receipts, store.audit, store.commit_calls) == before
    assert len(store.lookups) == lookups + 1 and not host.calls and not host.inspection_calls


@pytest.mark.parametrize("fault", ["level", "policy"])
def test_untimed_withdrawal_checks_authority_before_reserved_dispatch(scenario, fault):
    store, operations, _, host, owner = scenario
    request_and_approve(scenario)
    operations.execute(authenticated(owner), command(store, owner, "revoke", "withdraw"))
    binding = replace(binding_for(store, host), host_clock_bound_us=None)

    def revoke_authority():
        store.before_commit = None
        if fault == "level":
            store.actors[owner.key] = replace(
                owner, caller=replace(owner.caller, level=LEVEL_READ)
            )
        else:
            store.current = replace(
                store.current, limits=replace(store.current.limits, revision="new")
            )

    store.before_commit = revoke_authority
    before = (store.record, dict(store.receipts), list(store.audit))
    lookups, commits = len(store.lookups), store.commit_calls
    with pytest.raises(GrantOperationError, match="conditional_conflict") as refused:
        operations.apply_pending(authenticated(owner), store.key, "withdraw", "ack", binding, host)
    assert not refused.value.may_have_applied
    assert len(store.lookups) == lookups + 1 and store.commit_calls == commits + 1
    assert (store.record, store.receipts, store.audit) == before and not host.calls


@pytest.mark.parametrize(
    "fault", ["key", "launch", "operation", "version", "baseline", "authority"]
)
def test_portable_confirmation_refuses_stale_or_unrelated_reply(scenario, fault):
    store, operations, _, host, _ = scenario
    reviewer, approval, _ = request_and_approve(scenario)
    intent = store.record.intent
    approved_us = (intent.expires_at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(
        microseconds=1
    )
    reply = portable_confirmation(intent, earliest=approved_us, latest=approved_us)
    if fault == "key":
        reply = replace(reply, intent=replace(intent, key=replace(store.key, grant_id="other")))
    elif fault == "launch":
        reply = replace(
            reply,
            intent=replace(
                intent,
                destination=replace(
                    intent.destination,
                    launch=replace(intent.destination.launch, launch_id="other"),
                ),
            ),
        )
    elif fault == "operation":
        reply = replace(reply, intent=replace(intent, operation_id="old"))
    elif fault == "version":
        reply = replace(reply, version=0)
    elif fault == "baseline":
        store.record = replace(store.record, last_acknowledged_version=1)
    else:

        def revoke_authority():
            store.before_commit = None
            store.current = replace(
                store.current, limits=replace(store.current.limits, revision="new")
            )

        store.before_commit = revoke_authority
    before = (store.record, dict(store.receipts), list(store.audit))
    lookups, commits = len(store.lookups), store.commit_calls
    with pytest.raises(GrantOperationError) as refused:
        operations.confirm(authenticated(reviewer), store.key, approval.operation_id, "ack", reply)
    assert refused.value.may_have_applied
    assert len(store.lookups) == lookups + 1
    assert store.commit_calls == commits + int(fault == "authority")
    assert (store.record, store.receipts, store.audit) == before and not host.calls
