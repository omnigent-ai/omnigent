"""Atomic grant intents using isolated memory, with no database or live RPC."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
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
    TrustedHostBinding,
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
    """Only test implementation of the grant store's atomic authority/CAS contract."""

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
        )

    def lookup(self, key, actor, operation_id):
        with self.lock:
            self.lookups.append((key, actor, operation_id))
            return deepcopy(self._snapshot(key, actor, operation_id))

    def commit(self, expected, record, receipt, audit):
        if self.before_commit:
            self.before_commit()
        with self.lock:
            self.in_transaction = True
            try:
                # Equality covers the keyed owner, policy, levels, accounts, roles,
                # generation, destination, and prior PK/revision/status/pending intent.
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
        assert observed is not None
        self.store.current = replace(
            self.store.current,
            provider=replace(self.store.current.provider, version=observed.grant.version),
        )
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


@pytest.mark.parametrize(
    "fault",
    [
        "level",
        "owner",
        "policy",
        "requester_role",
        "reviewer_role",
        "account",
        "generation",
        "destination",
    ],
)
@pytest.mark.parametrize("creation", [False, True])
def test_authority_loss_before_commit_is_atomic(scenario, fault, creation):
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

    def lose_authority():
        store.before_commit = None
        if fault == "level":
            store.actors[actor.key] = replace(
                actor, caller=replace(actor.caller, level=LEVEL_READ)
            )
        elif fault == "owner":
            store.current = replace(
                store.current, project=replace(store.current.project, user_id="new@example.test")
            )
        elif fault == "policy":
            store.current = replace(
                store.current, limits=replace(store.current.limits, revision="new-policy")
            )
        elif fault == "requester_role":
            role = replace(store.current.requester.role, active_session_id="replacement")
            store.current = replace(
                store.current, requester=replace(store.current.requester, role=role)
            )
        elif fault == "reviewer_role":
            changed = replace(
                reviewer, role=replace(reviewer.role, active_session_id="replacement")
            )
            store.current = replace(store.current, reviewers=(changed,))
        elif fault == "account":
            store.generations[actor.key.principal_id] = "new-account"
        elif fault == "generation":
            store.current = replace(
                store.current,
                provider=replace(
                    store.current.provider,
                    launch=replace(store.current.provider.launch, generation="replacement"),
                ),
            )
        else:
            store.destination = replace(
                store.destination,
                host_launch=replace(store.destination.host_launch, host_id="replacement"),
            )

    store.before_commit = lose_authority
    with pytest.raises(GrantOperationError):
        operations.execute(authenticated(actor), candidate)
    assert (store.record, store.receipts, store.audit) == before
    assert host.calls == []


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
    assert (
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack-op", binding, host
        ).status
        == "approved"
    )
    assert host.calls == [binding.change, binding.change]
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
    with pytest.raises(GrantOperationError, match="unverified_binding"):
        operations.apply_pending(
            authenticated(reviewer), store.key, approval.operation_id, "ack", binding, host
        )
    assert not host.calls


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
    operations.execute(authenticated(reviewer), command(store, reviewer, "deny", "deny-op"))
    with pytest.raises(GrantOperationError, match="terminal_or_pending"):
        operations.execute(
            authenticated(requester),
            command(store, requester, "request", "new-op", replace(request, request_id="new")),
        )
    assert not host.calls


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


def test_minimal_audit_has_identifiers_without_capabilities_or_host_replies(scenario):
    store, _, _, _, _ = scenario
    request_and_approve(scenario)
    event = asdict(store.audit[-1])
    assert set(event) == {"key", "operation_id", "actor", "action", "revision", "at"}
    assert "example.test" not in repr(
        {key: value for key, value in event.items() if key != "actor"}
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


def test_32_requests_keep_history_and_reserve_revoke_and_ack(scenario):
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
                expected_version=store.current.provider.version,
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
            expected_version=store.current.provider.version,
            expires_at=request.expires_at + timedelta(seconds=1),
        )
        with pytest.raises(GrantOperationError, match=r"request_history_full|used_request_id"):
            operations.execute(
                authenticated(requester),
                command(store, requester, "request", f"overflow-{request_id}", overflow),
            )
    assert (store.record, store.receipts, store.audit, host.calls) == before
    operations.execute(authenticated(owner), command(store, owner, "revoke", "revoke-op"))
    operations.apply_pending(
        authenticated(owner), store.key, "revoke-op", "revoke-ack", binding_for(store, host), host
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
        expected_version=store.current.provider.version,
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
