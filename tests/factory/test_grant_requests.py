"""Isolated adapter contracts; no server, SQL, delivery transport or host calls."""

from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import ValidationError

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryAuthority, FactoryCaller
from omnigent.factory.grant_requests import (
    REQUIRED_SESSION_LABELS,
    FactoryGrantAdapter,
    GrantSession,
    VerifiedGrantContext,
)
from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY
from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlLaunch,
    NetworkGrantChange,
    NetworkGrantObservation,
)
from omnigent.inner.egress.grants import GrantSnapshot
from omnigent.planes.grant_decisions import GrantActor
from omnigent.planes.grant_operations import (
    AuthenticatedGrantActor,
    GrantDestination,
    GrantOperationError,
    TrustedHostBinding,
    TrustedRevokeEvidence,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.server.mcp_identity import _TURN_ACTOR_LABEL
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from tests.planes.test_grant_decisions import capability as capability
from tests.planes.test_grant_decisions import current as current
from tests.planes.test_grant_operations import MemoryGrantStore


class _Boundary:
    def __init__(self, current):
        requester = replace(
            current.requester,
            caller=replace(
                current.requester.caller,
                authority=FactoryAuthority(current.requester.caller.user_id),
            ),
        )
        reviewer = replace(
            current.reviewers[0],
            caller=replace(
                current.reviewers[0].caller,
                user_id="reviewer@example.test",
                authority=FactoryAuthority("reviewer@example.test"),
            ),
        )
        current = replace(current, requester=requester, reviewers=(reviewer,))
        self.actor = requester
        self.proofs = {}
        for actor in (requester, reviewer):
            source = Conversation(
                actor.key.session_id,
                0,
                0,
                actor.key.session_id,
                project_id=current.project.id,
                runner_id="runner",
                host_id="host",
                labels={PROJECT_IDENTITY_LABEL_KEY: actor.key.role_id},
            )
            self.proofs[source.id] = GrantSession(
                source, actor.key.principal_id, "runner", REQUIRED_SESSION_LABELS
            )
        target = GrantDestination(
            current.provider.launch,
            NetworkControlLaunch("host", requester.key.session_id, "runner"),
            HttpNetworkDestination("api.example.test", 443),
            current.provider.capability,
        )
        owner = GrantActor(FactoryCaller(current.project.user_id, current.project, LEVEL_MANAGE))
        self.store = MemoryGrantStore(current, target, (requester, reviewer, owner))
        self.enabled = True
        self.context_calls = 0
        self.pending = None
        self.binding = self.observation = self.recovery = None
        self.accepted = {}
        self.sink_mode = "accept"
        self.sink_calls = 0
        self.adapter = FactoryGrantAdapter(
            self.store, self.context, enabled=lambda: self.enabled, sink=self.sink
        )

    def context(self):
        self.context_calls += 1
        return VerifiedGrantContext(
            AuthenticatedGrantActor(self.actor, "account-1", 0),
            tuple(self.proofs.values()),
            self.pending,
            self.binding,
            self.observation,
            self.recovery,
        )

    def sink(self, delivery):
        assert not self.store.in_transaction
        assert delivery.operation_id in self.store.receipts
        self.sink_calls += 1
        if self.sink_mode == "old":
            raise NotImplementedError
        if self.sink_mode == "ambiguous":
            return None
        self.accepted.setdefault(delivery.stable_key, delivery)
        if self.sink_mode == "lost_reply":
            raise TimeoutError
        return True

    def request_fields(self, **changes):
        return {
            "action": "request",
            "grant_id": "grant",
            "operation_id": "request-op",
            "expected_revision": 0,
            "request_id": "request-1",
            "destination": self.store.destination.destination,
            "requested_at": self.store.current.now,
            "expires_at": self.store.current.now + timedelta(seconds=30),
            **changes,
        }

    def request(self):
        result = self.adapter.invoke(self.request_fields())
        self.pending = result.delivery
        assert self.pending is not None and not result.retry_recommended
        return result

    def decide_fields(self, **changes):
        return {
            "action": "approve",
            "grant_id": "grant",
            "operation_id": "approve-op",
            "expected_revision": 1,
            "request_id": "request-1",
            **changes,
        }

    def approve(self):
        self.request()
        self.actor = self.store.current.reviewers[0]
        return self.adapter.invoke(self.decide_fields())


@pytest.fixture
def boundary(current):
    return _Boundary(current)


@pytest.mark.parametrize("gate", [None, False, "error"])
def test_gate_hides_and_refuses_before_parsing_or_context(boundary, gate):
    def enabled():
        if gate == "error":
            raise RuntimeError("unreadable")
        return gate

    adapter = FactoryGrantAdapter(
        boundary.store, boundary.context, enabled=enabled if gate is not None else None
    )
    assert not adapter.visible()
    with pytest.raises(GrantOperationError, match="unavailable"):
        adapter.invoke({"authority": "untrusted"})
    with pytest.raises(GrantOperationError, match="unavailable"):
        adapter.deliver(None)
    assert boundary.context_calls == 0 and boundary.store.lookups == []


def test_live_gate_and_single_lookup_commit_receipt_budget(boundary):
    assert boundary.adapter.visible()
    boundary.request()
    assert len(boundary.store.lookups) == boundary.store.commit_calls == 1
    assert len(boundary.store.receipts) == len(boundary.store.audit) == 1
    assert boundary.sink_calls == 0
    boundary.enabled = False
    assert not boundary.adapter.visible()
    with pytest.raises(GrantOperationError, match="unavailable"):
        boundary.adapter.deliver(boundary.pending)
    assert len(boundary.store.lookups) == 1


@pytest.mark.parametrize(
    "field",
    ["authority", "actor", "reviewer", "evidence", "host_command", "level", "labels", "text"],
)
def test_only_operation_fields_are_accepted(boundary, field):
    with pytest.raises(ValidationError):
        boundary.adapter.invoke(boundary.request_fields(**{field: "untrusted"}))
    assert boundary.context_calls == 0 and boundary.store.lookups == []


@pytest.mark.parametrize("cap_source", ["immutable", "forwarded", "actor", "missing", "malformed"])
def test_caps_cannot_borrow_owner_authority_for_manager_limit(boundary, cap_source):
    proof = boundary.proofs[boundary.actor.key.session_id]
    labels = proof.conversation.labels
    if cap_source == "immutable":
        labels[TURN_LEVEL_CAP_LABEL] = str(LEVEL_EDIT)
    elif cap_source == "forwarded":
        labels[FORWARDED_INPUT_CAP_LABEL] = '{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": 2}'
    elif cap_source == "actor":
        proof = replace(proof, policy_actor={LEVEL_CAP_ACTOR_KEY: str(LEVEL_EDIT)})
    elif cap_source == "missing":
        proof = replace(proof, loaded_label_keys=proof.loaded_label_keys - {TURN_LEVEL_CAP_LABEL})
    else:
        labels[FORWARDED_INPUT_CAP_LABEL] = "unreadable"
    boundary.proofs[proof.conversation.id] = proof
    # The credential owns the project, but this Editor-capped turn cannot extend its limits.
    error = OmnigentError if cap_source == "malformed" else GrantOperationError
    reason = (
        "cap cannot be saved or read"
        if cap_source == "malformed"
        else "unverified_cap"
        if cap_source == "missing"
        else "unauthorized"
    )
    with pytest.raises(error, match=reason):
        boundary.adapter.invoke(
            boundary.request_fields(expires_at=boundary.store.current.now + timedelta(seconds=60))
        )
    assert boundary.store.commit_calls == 0 and boundary.sink_calls == 0


@pytest.mark.parametrize("fault", ["runner", "session", "role", "turn", "launch", "archive"])
def test_verified_source_and_launch_must_match_current_snapshot(boundary, fault):
    proof = boundary.proofs[boundary.actor.key.session_id]
    source = proof.conversation
    if fault == "runner":
        source.runner_id = "replacement"
    elif fault == "session":
        source.id = "replacement"
    elif fault == "role":
        source.labels[PROJECT_IDENTITY_LABEL_KEY] = "replacement"
    elif fault == "turn":
        source.labels[_TURN_ACTOR_LABEL] = "asker@example.test"
    elif fault == "launch":
        source.host_id = "replacement"
    else:
        source.archived = True
    with pytest.raises(GrantOperationError):
        boundary.request()
    assert boundary.store.commit_calls == 0


@pytest.mark.parametrize("phase", ["request", "delivery", "decision"])
@pytest.mark.parametrize(
    "fault", ["principal", "role", "child", "sibling", "root", "unknown", "revoked"]
)
def test_reviewer_independence_is_current_without_tree_reads(boundary, phase, fault):
    if phase != "request":
        boundary.request()
    requester, reviewer = boundary.store.current.requester, boundary.store.current.reviewers[0]
    proof = boundary.proofs[reviewer.key.session_id]
    if fault == "principal":
        reviewer = replace(
            reviewer,
            caller=replace(
                reviewer.caller, authority=FactoryAuthority(requester.key.principal_id)
            ),
        )
    elif fault == "role":
        reviewer = requester
    elif fault == "child":
        proof.conversation.parent_conversation_id = requester.key.session_id
    elif fault == "sibling":
        proof.conversation.root_conversation_id = requester.key.session_id
    elif fault == "root":
        proof.conversation.root_conversation_id = ""
    elif fault == "unknown":
        reviewer = replace(
            reviewer, caller=replace(reviewer.caller, authority=FactoryAuthority(None))
        )
    else:
        reviewer = replace(reviewer, role=replace(reviewer.role, active_session_id=None))
    boundary.store.current = replace(boundary.store.current, reviewers=(reviewer,))
    with pytest.raises(GrantOperationError):
        if phase == "request":
            boundary.request()
        elif phase == "delivery":
            boundary.adapter.deliver(boundary.pending)
        else:
            boundary.actor = reviewer
            boundary.store.actors[reviewer.key] = reviewer
            boundary.adapter.invoke(boundary.decide_fields())
    assert boundary.sink_calls == 0
    assert boundary.store.commit_calls == (0 if phase == "request" else 1)


def test_candidate_bound_and_selection_of_only_one(boundary):
    reviewer = boundary.store.current.reviewers[0]
    boundary.store.current = replace(boundary.store.current, reviewers=(reviewer,) * 6)
    with pytest.raises(GrantOperationError, match="reviewer_bound"):
        boundary.request()
    boundary.store.current = replace(boundary.store.current, reviewers=(reviewer,) * 5)
    result = boundary.request()
    assert result.delivery.recipient == reviewer.key
    boundary.adapter.deliver(result.delivery)
    assert boundary.sink_calls == 1 and len(boundary.accepted) == 1


@pytest.mark.parametrize(
    "mode,outcome",
    [
        ("accept", "accepted"),
        ("lost_reply", "unknown"),
        ("ambiguous", "pending"),
        ("old", "unsupported"),
    ],
)
def test_post_commit_delivery_dedup_and_acceptance_never_grant_access(boundary, mode, outcome):
    boundary.request()
    boundary.sink_mode = mode
    start = len(boundary.store.lookups)
    result = boundary.adapter.deliver(boundary.pending)
    assert result.outcome == outcome and not result.retry_recommended
    assert len(boundary.store.lookups) == start + 1
    assert boundary.store.commit_calls == 1 and boundary.store.record.status == "requested"
    if mode in {"accept", "lost_reply"}:
        original = boundary.pending
        boundary.sink_mode = "accept"
        boundary.adapter.deliver(original)
        assert len(boundary.accepted) == 1
        assert next(iter(boundary.accepted.values())) == original
    assert not boundary.adapter.invoke(
        {"action": "inspect", "grant_id": "grant"}
    ).retry_recommended


def test_wrong_pending_session_and_replays_cannot_decide(boundary):
    boundary.request()
    with pytest.raises(GrantOperationError, match="wrong_decision_session"):
        boundary.adapter.invoke(boundary.decide_fields())
    boundary.actor = boundary.store.current.reviewers[0]
    frozen = boundary.pending
    boundary.pending = replace(frozen, recipient=replace(frozen.recipient, session_id="wrong"))
    with pytest.raises(GrantOperationError):
        boundary.adapter.invoke(boundary.decide_fields())
    boundary.pending = frozen
    with pytest.raises(GrantOperationError, match="wrong_decision_session"):
        boundary.adapter.invoke(boundary.decide_fields(request_id="other"))
    approved = boundary.adapter.invoke(boundary.decide_fields())
    assert approved.receipt.status == "approved" and not approved.retry_recommended
    replay = boundary.adapter.invoke(boundary.decide_fields())
    assert replay.receipt == approved.receipt and boundary.store.commit_calls == 2
    with pytest.raises(GrantOperationError, match="conflicting_operation_id"):
        boundary.adapter.invoke(boundary.decide_fields(action="deny"))
    with pytest.raises(GrantOperationError):
        boundary.adapter.deliver(frozen)


def test_request_replay_never_creates_another_delivery(boundary):
    first = boundary.request()
    replay = boundary.adapter.invoke(boundary.request_fields())
    assert replay.receipt == first.receipt and replay.delivery is None
    assert len(boundary.store.receipts) == boundary.store.commit_calls == 1
    with pytest.raises(GrantOperationError, match="conflicting_operation_id"):
        boundary.adapter.invoke(boundary.request_fields(request_id="different"))


def test_turn_attribution_cannot_supply_credential_authority(boundary):
    requester = boundary.actor
    asker = "asker@example.test"
    boundary.actor = replace(requester, caller=replace(requester.caller, user_id=asker))
    boundary.store.actors[requester.key] = boundary.actor
    boundary.store.current = replace(boundary.store.current, requester=boundary.actor)
    boundary.proofs[requester.key.session_id].conversation.labels[_TURN_ACTOR_LABEL] = asker
    result = boundary.request()
    assert result.receipt.command.actor.principal_id == requester.key.principal_id
    assert result.receipt.command.actor.principal_id != asker


@pytest.mark.parametrize(
    "fault,code",
    [
        ("actor", "actor_mismatch"),
        ("account", "stale_account"),
        ("permission", "unauthorized"),
        ("unsupported", "unsupported_capability"),
        ("revision", "stale_revision"),
        ("no_reviewer", "no_independent_reviewer"),
    ],
)
def test_current_operation_authority_and_refusals_are_preserved(boundary, fault, code):
    fields = boundary.request_fields()
    if fault == "actor":
        boundary.store.actors[boundary.actor.key] = boundary.store.current.reviewers[0]
    elif fault == "account":
        boundary.store.generations[boundary.actor.key.principal_id] = "replacement"
    elif fault == "permission":
        changed = replace(boundary.actor, caller=replace(boundary.actor.caller, level=LEVEL_READ))
        boundary.store.actors[changed.key] = changed
        boundary.actor = changed
    elif fault == "unsupported":
        boundary.store.current = replace(
            boundary.store.current,
            provider=replace(boundary.store.current.provider, http_supported=False),
        )
    elif fault == "revision":
        fields["expected_revision"] = 1
    else:
        boundary.store.current = replace(boundary.store.current, reviewers=())
    with pytest.raises(GrantOperationError, match=code):
        boundary.adapter.invoke(fields)
    assert boundary.store.commit_calls == 0 and boundary.sink_calls == 0


@pytest.mark.parametrize(
    "error,outcome",
    [
        (NotImplementedError, "unsupported"),
        (TimeoutError, "unknown"),
        (ConnectionError, "unknown"),
    ],
)
def test_older_or_ambiguous_operation_boundary_has_no_fallback(boundary, error, outcome):
    calls = []

    def unavailable(*args):
        calls.append(args)
        raise error

    boundary.store.lookup = unavailable
    result = boundary.adapter.invoke(boundary.request_fields())
    assert result.outcome == outcome and not result.retry_recommended
    assert len(calls) == 1 and boundary.store.commit_calls == boundary.sink_calls == 0


@pytest.mark.parametrize("fault", ["grant", "account", "role", "gate", "audit", "lost_reply"])
def test_commit_races_have_no_second_lookup_or_delivery(boundary, fault):
    def change():
        if fault == "grant":
            boundary.store.current = replace(
                boundary.store.current,
                limits=replace(boundary.store.current.limits, revision="replacement"),
            )
        elif fault == "account":
            boundary.store.generations[boundary.actor.key.principal_id] = "replacement"
        elif fault == "role":
            boundary.store.actors[boundary.actor.key] = replace(
                boundary.actor, caller=replace(boundary.actor.caller, level=LEVEL_READ)
            )
        elif fault == "gate":
            boundary.enabled = False
        elif fault == "audit":
            boundary.store.fail_audit = True

    if fault == "gate":
        original_context = boundary.context

        def gated_context():
            context = original_context()
            boundary.enabled = False
            return context

        boundary.adapter._context = gated_context
    elif fault == "lost_reply":
        commit = boundary.store.commit

        def lose_reply(*args):
            assert commit(*args)
            raise TimeoutError

        boundary.store.commit = lose_reply
    else:
        boundary.store.before_commit = change
    if fault == "lost_reply":
        result = boundary.adapter.invoke(boundary.request_fields())
        assert result.outcome == "unknown" and result.delivery is None
        assert boundary.store.record is not None
    else:
        with pytest.raises((GrantOperationError, RuntimeError)):
            boundary.adapter.invoke(boundary.request_fields())
        assert boundary.store.record is None and boundary.store.receipts == {}
    assert len(boundary.store.lookups) == (0 if fault == "gate" else 1)
    assert boundary.sink_calls == 0


def test_outside_limit_refusal_and_denial_create_no_intent(boundary):
    with pytest.raises(GrantOperationError, match="outside_owner_limits"):
        boundary.adapter.invoke(
            boundary.request_fields(expires_at=boundary.store.current.now + timedelta(seconds=60))
        )
    boundary.request()
    boundary.actor = boundary.store.current.reviewers[0]
    denied = boundary.adapter.invoke(boundary.decide_fields(action="deny"))
    assert denied.receipt.status == "denied" and not denied.retry_recommended
    assert boundary.store.record.intent is None


@pytest.mark.parametrize(
    "fault,expected_confirmation",
    [
        (None, "confirmed"),
        ("pending", "pending"),
        ("missing", "unknown"),
        ("deadline", "unknown"),
        ("session", "unknown"),
        ("scope", "unknown"),
        ("generation", "unknown"),
    ],
)
def test_inspection_requires_current_exact_confirmed_enforcement(
    boundary, fault, expected_confirmation
):
    """Synthetic evidence exercises inspection without real host delivery."""
    boundary.approve()
    record = boundary.store.record
    intent = record.intent
    generation = object()
    change = NetworkGrantChange(
        intent.destination.host_launch,
        intent.destination.destination,
        generation,
        intent.expected_version,
        130.0,
    )
    boundary.binding = TrustedHostBinding(intent, change, intent.expires_at)
    boundary.observation = NetworkGrantObservation(
        change.launch,
        change.destination,
        GrantSnapshot(generation, intent.expected_version + 1, 130.0, False),
        100.0,
        change,
        "grant",
        130.0,
        False,
    )
    # The fixture supplies already acknowledged state; the adapter never applies or acks it.
    boundary.store.record = replace(record, pending_operation=None)
    boundary.store.current = replace(
        boundary.store.current,
        provider=replace(boundary.store.current.provider, version=intent.expected_version + 1),
    )
    if fault == "pending":
        boundary.store.record = record
    elif fault == "missing":
        boundary.observation = None
    elif fault == "deadline":
        boundary.binding = replace(boundary.binding, bound_expires_at=None)
    elif fault == "session":
        boundary.observation = replace(
            boundary.observation, launch=replace(change.launch, session_id="other")
        )
    elif fault == "scope":
        boundary.observation = replace(
            boundary.observation, destination=HttpNetworkDestination("other.example.test", 443)
        )
    elif fault == "generation":
        boundary.observation = replace(
            boundary.observation, grant=replace(boundary.observation.grant, generation=object())
        )
    writes, reads = boundary.store.commit_calls, len(boundary.store.lookups)
    result = boundary.adapter.invoke({"action": "inspect", "grant_id": "grant"})
    assert result.inspection is not None
    assert result.inspection.confirmation == expected_confirmation
    assert result.retry_recommended is (fault is None)
    assert boundary.store.commit_calls == writes and len(boundary.store.lookups) == reads + 1


def test_recovery_requires_trusted_evidence_and_keeps_one_attempt_budget(boundary):
    boundary.approve()
    boundary.actor = boundary.store.current.requester
    revoked = boundary.adapter.invoke(
        {
            "action": "revoke",
            "grant_id": "grant",
            "operation_id": "revoke-op",
            "expected_revision": 2,
        }
    )
    assert revoked.receipt.status == "revoking" and not revoked.retry_recommended
    args = {
        "action": "recover_revoke",
        "grant_id": "grant",
        "operation_id": "recovery-op",
        "expected_revision": 3,
        "expected_pending_operation": "revoke-op",
        "expected_provider_version": 5,
    }
    with pytest.raises(GrantOperationError, match="unverified_recovery"):
        boundary.adapter.invoke(args)
    record = boundary.store.record
    intent = record.approval_intent
    generation = object()
    change = NetworkGrantChange(
        intent.destination.host_launch, intent.destination.destination, generation, 4, 130.0
    )
    bound = TrustedHostBinding(intent, change, intent.expires_at)
    observed = NetworkGrantObservation(
        change.launch,
        change.destination,
        GrantSnapshot(generation, 5, 130.0, False),
        100.0,
        change,
        "grant",
        130.0,
        False,
    )
    boundary.recovery = TrustedRevokeEvidence(3, "revoke-op", bound, observed)
    reads, writes = len(boundary.store.lookups), boundary.store.commit_calls
    recovered = boundary.adapter.invoke(args)
    assert recovered.receipt.status == "revoking" and not recovered.retry_recommended
    assert boundary.store.record.pending_operation == "recovery-op"
    assert len(boundary.store.lookups) == reads + 1 and boundary.store.commit_calls == writes + 1
    assert boundary.sink_calls == 0
