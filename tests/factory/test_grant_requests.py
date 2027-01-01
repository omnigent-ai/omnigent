"""Isolated adapter contracts; no server, SQL, delivery transport or host calls."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryAuthority, FactoryCaller
from omnigent.factory.grant_requests import (
    REQUIRED_SESSION_LABELS,
    FactoryGrantAdapter,
    GrantSession,
    TrustedGrantClock,
    VerifiedGrantContext,
    _actor,
    _Attempt,
    _independent,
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
    GrantOperations,
    TrustedHostBinding,
    TrustedRevokeEvidence,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.server.mcp_identity import _TURN_ACTOR_LABEL
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from tests.planes.test_grant_decisions import capability as capability
from tests.planes.test_grant_decisions import current as current
from tests.planes.test_grant_operations import (
    GrantProvider,
    HostService,
    MemoryGrantStore,
    binding_for,
    portable_confirmation,
)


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
        # Explicit synthetic clock guarantees, not measurements or production defaults.
        self.store.project_clock_bound_us = 0
        self.clock = TrustedGrantClock(target, host_clock_bound_us=0)
        self.reply = None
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
            clock=self.clock,
            reply=self.reply,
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

    async def project_action(self, arguments, delivery, acknowledgement="project-ack"):
        return await self.adapter._invoke_project_action(
            arguments, ack_operation_id=acknowledgement, apply_pending=delivery
        )

    def confirm(self, *, shortening_us=0, latest_offset_us=0, host_bound=0):
        """Supply a synthetic verified UTC window through the existing receipt path."""
        intent = self.store.record.intent
        approved_us = (intent.expires_at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(
            microseconds=1
        )
        reply = portable_confirmation(
            intent,
            earliest=approved_us - shortening_us,
            latest=approved_us + latest_offset_us,
            host_bound=host_bound,
        )
        receipt = GrantOperations(self.store).confirm(
            AuthenticatedGrantActor(self.actor, "account-1", 0),
            self.store.key,
            intent.operation_id,
            "approval-ack",
            reply,
        )
        return receipt, reply


@pytest.fixture
def boundary(current):
    return _Boundary(current)


@pytest.mark.parametrize("gate", [None, False, "error", "missing_store"])
async def test_gate_hides_and_refuses_before_parsing_or_context(boundary, gate):
    def enabled():
        if gate == "error":
            raise RuntimeError("unreadable")
        return True if gate == "missing_store" else gate

    adapter = FactoryGrantAdapter(
        None if gate == "missing_store" else boundary.store,
        boundary.context,
        enabled=enabled if gate is not None else None,
    )
    assert not adapter.visible()
    with pytest.raises(GrantOperationError, match="unavailable"):
        adapter.invoke({"authority": "untrusted"})
    with pytest.raises(GrantOperationError, match="unavailable"):
        adapter.deliver(None)
    delivery = AsyncMock()
    with pytest.raises(GrantOperationError, match="unavailable"):
        await adapter._invoke_project_action(
            {}, ack_operation_id="project-ack", apply_pending=delivery
        )
    delivery.assert_not_awaited()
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


@pytest.mark.parametrize("fault", ["permission", "person", "cap", "role", "workspace"])
def test_known_unauthorized_callers_do_not_load_grants(boundary, fault):
    if fault == "permission":
        boundary.actor = replace(
            boundary.actor, caller=replace(boundary.actor.caller, level=LEVEL_READ)
        )
    elif fault == "person":
        boundary.actor = GrantActor(
            FactoryCaller(
                boundary.store.current.project.user_id, boundary.store.current.project, LEVEL_READ
            )
        )
    elif fault == "cap":
        boundary.proofs[boundary.actor.key.session_id].conversation.labels[
            TURN_LEVEL_CAP_LABEL
        ] = str(LEVEL_EDIT)
    elif fault == "role":
        boundary.actor = replace(
            boundary.actor, role=replace(boundary.actor.role, active_session_id=None)
        )
    else:
        context = boundary.context

        def wrong_workspace():
            verified = context()
            return replace(
                verified, authenticated=replace(verified.authenticated, workspace_id=-1)
            )

        boundary.adapter._context = wrong_workspace
    boundary.store.actors[boundary.actor.key] = boundary.actor
    reason = "workspace_mismatch" if fault == "workspace" else "unauthorized"
    with pytest.raises(GrantOperationError, match=reason):
        boundary.request()
    assert boundary.store.lookups == []
    assert boundary.store.commit_calls == boundary.sink_calls == 0


def test_only_operation_fields_are_accepted(boundary):
    fields = dict.fromkeys(
        (
            "authority",
            "actor",
            "reviewer",
            "evidence",
            "host_command",
            "level",
            "labels",
            "text",
            "clock",
            "reply",
            "host_clock_bound_us",
            "project_clock_bound_us",
            "earliest_expiry_us",
            "latest_expiry_us",
            "last_acknowledged_version",
        ),
        "untrusted",
    )
    with pytest.raises(ValidationError) as rejected:
        boundary.adapter.invoke(boundary.request_fields(**fields))
    assert {error["loc"][-1] for error in rejected.value.errors()} == fields.keys()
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
                reviewer.caller,
                user_id=requester.caller.user_id,
                authority=FactoryAuthority(requester.key.principal_id),
            ),
        )
        proof = replace(proof, credential_owner=requester.key.principal_id)
        assert reviewer.key.role_id != requester.key.role_id
    elif fault == "role":
        reviewer = replace(reviewer, role=replace(reviewer.role, id=requester.role.id))
        proof.conversation.labels[PROJECT_IDENTITY_LABEL_KEY] = reviewer.role.id
        assert reviewer.key.principal_id != requester.key.principal_id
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
    boundary.proofs[proof.conversation.id] = proof
    if fault in {"principal", "role"}:
        assert reviewer.key.session_id != requester.key.session_id
        verified = boundary.context()
        assert _actor(reviewer, verified) == reviewer
        assert not _independent(reviewer, requester, verified)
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
    proof = boundary.proofs[reviewer.key.session_id]
    candidates = []
    for index in range(5):
        role_id = f"reviewer-{index}"
        session_id = f"session-{role_id}"
        principal = f"{role_id}@example.test"
        candidate = replace(
            reviewer,
            caller=replace(
                reviewer.caller,
                user_id=principal,
                authority=FactoryAuthority(principal),
                source_session_id=session_id,
            ),
            role=replace(reviewer.role, id=role_id, active_session_id=session_id),
        )
        candidates.append(candidate)
        source = replace(
            proof.conversation,
            id=session_id,
            root_conversation_id=session_id,
            labels={PROJECT_IDENTITY_LABEL_KEY: role_id},
        )
        boundary.proofs[session_id] = replace(
            proof, conversation=source, credential_owner=principal
        )
        boundary.store.actors[candidate.key] = candidate
        boundary.store.generations[principal] = "account-1"
    candidates.append(reviewer)
    boundary.store.current = replace(
        boundary.store.current,
        reviewers=tuple(candidates),
        eligible_reviewer_ids=frozenset(candidate.role.id for candidate in candidates),
    )
    with pytest.raises(GrantOperationError, match="reviewer_bound"):
        boundary.request()
    boundary.store.current = replace(boundary.store.current, reviewers=tuple(candidates[1:]))
    assert len({candidate.key for candidate in boundary.store.current.reviewers}) == 5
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
    commit = boundary.store.commit

    def lose_reply(*args):
        assert commit(*args)
        raise TimeoutError

    boundary.store.commit = lose_reply
    uncertain = boundary.adapter.invoke(boundary.decide_fields())
    assert uncertain.outcome == "unknown" and uncertain.delivery is None
    assert not uncertain.retry_recommended
    boundary.store.commit = commit
    approved = boundary.adapter.invoke(boundary.decide_fields())
    assert approved.receipt.status == "approved" and not approved.retry_recommended
    replay = boundary.adapter.invoke(boundary.decide_fields())
    assert replay.receipt == approved.receipt and boundary.store.commit_calls == 2
    boundary.confirm()
    before = (boundary.store.record, dict(boundary.store.receipts), boundary.store.commit_calls)
    reads = len(boundary.store.lookups)
    replay = boundary.adapter.invoke(boundary.decide_fields())
    assert replay.receipt == approved.receipt
    assert replay.delivery is None and not replay.retry_recommended
    assert (boundary.store.record, boundary.store.receipts, boundary.store.commit_calls) == before
    assert len(boundary.store.lookups) == reads + 1 and boundary.sink_calls == 0
    for changes, reason in (
        ({"action": "deny"}, "conflicting_operation_id"),
        ({"expected_revision": 0}, "conflicting_operation_id"),
        ({"operation_id": "request-op"}, "conflicting_operation_id"),
        ({"operation_id": "late-decision"}, "stale_pending_decision"),
        ({"request_id": "other"}, "wrong_decision_session"),
    ):
        with pytest.raises(GrantOperationError, match=reason):
            boundary.adapter.invoke(boundary.decide_fields(**changes))
    assert (boundary.store.record, boundary.store.receipts, boundary.store.commit_calls) == before
    with pytest.raises(GrantOperationError):
        boundary.adapter.deliver(frozen)


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("account", "stale_account"),
        ("permission", "unauthorized"),
        ("cap", "unauthorized"),
        ("reviewer", "no_independent_reviewer"),
        ("child", "no_independent_reviewer"),
        ("recipient", "wrong_decision_session"),
        ("reference", "stale_pending_decision"),
        ("revision", "stale_pending_decision"),
        ("scope", "lineage_mismatch"),
        ("lineage", "authority_lost"),
        ("limits", "stale_owner_limits"),
        ("gate", "unavailable"),
    ],
)
def test_recorded_decision_replay_rechecks_current_authority(boundary, fault, reason):
    boundary.approve()
    boundary.confirm()
    store = boundary.store
    if fault == "account":
        store.generations[boundary.actor.key.principal_id] = "replacement"
    elif fault == "permission":
        boundary.actor = replace(
            boundary.actor, caller=replace(boundary.actor.caller, level=LEVEL_READ)
        )
        store.actors[boundary.actor.key] = boundary.actor
    elif fault == "cap":
        boundary.proofs[boundary.actor.key.session_id].conversation.labels[
            TURN_LEVEL_CAP_LABEL
        ] = str(LEVEL_EDIT)
    elif fault == "reviewer":
        store.current = replace(store.current, eligible_reviewer_ids=frozenset())
    elif fault == "child":
        boundary.proofs[
            boundary.actor.key.session_id
        ].conversation.parent_conversation_id = store.current.requester.key.session_id
    elif fault == "recipient":
        boundary.pending = replace(
            boundary.pending, recipient=replace(boundary.pending.recipient, session_id="other")
        )
    elif fault == "reference":
        boundary.pending = replace(
            boundary.pending, key=replace(boundary.pending.key, grant_id="other")
        )
    elif fault == "revision":
        boundary.pending = replace(boundary.pending, revision=boundary.pending.revision + 1)
    elif fault == "scope":
        store.destination = replace(
            store.destination, destination=HttpNetworkDestination("other.example.test", 443)
        )
    elif fault == "lineage":
        store.record = replace(
            store.record,
            request=replace(
                store.record.request,
                requester=replace(
                    store.record.request.requester, principal_id="other@example.test"
                ),
            ),
        )
    elif fault == "limits":
        store.current = replace(
            store.current, limits=replace(store.current.limits, revision="replacement")
        )
    else:
        lookup = store.lookup

        def close_after_lookup(*args):
            found = lookup(*args)
            boundary.enabled = False
            return found

        store.lookup = close_after_lookup
    before = (store.record, dict(store.receipts), list(store.audit), store.commit_calls)
    reads = len(store.lookups)
    with pytest.raises(GrantOperationError, match=reason):
        boundary.adapter.invoke(boundary.decide_fields())
    assert (store.record, store.receipts, store.audit, store.commit_calls) == before
    assert len(store.lookups) == reads + (0 if fault in {"permission", "cap"} else 1)
    assert boundary.sink_calls == 0


def test_request_replay_never_creates_another_delivery(boundary):
    first = boundary.request()
    replay = boundary.adapter.invoke(boundary.request_fields())
    assert replay.receipt == first.receipt and replay.delivery is None
    assert len(boundary.store.receipts) == boundary.store.commit_calls == 1
    with pytest.raises(GrantOperationError, match="conflicting_operation_id"):
        boundary.adapter.invoke(boundary.request_fields(request_id="different"))


@pytest.mark.parametrize("race_at", ["after_lookup", "before_commit"])
def test_racing_request_replay_returns_receipt_without_delivery(boundary, monkeypatch, race_at):
    """Only the committing invocation may return a reviewer notification."""
    store = boundary.store
    arguments = boundary.request_fields()
    winner = None

    def commit_winner():
        nonlocal winner
        winner = boundary.adapter.invoke(arguments)
        assert winner.delivery is not None

    if race_at == "after_lookup":
        lookup = store.lookup

        def lookup_then_commit(key, actor, operation_id):
            found = lookup(key, actor, operation_id)
            assert found.receipt is None
            monkeypatch.setattr(store, "lookup", lookup)
            commit_winner()
            return found

        monkeypatch.setattr(store, "lookup", lookup_then_commit)
    else:

        def before_commit():
            store.before_commit = None
            commit_winner()

        store.before_commit = before_commit

    replay = boundary.adapter.invoke(arguments)
    assert winner is not None and replay.receipt == winner.receipt
    assert store.receipts == {arguments["operation_id"]: winner.receipt}
    assert len(store.audit) == store.record.revision == 1
    assert replay.delivery is None and boundary.sink_calls == 0
    assert store.commit_calls == 2 and len(store.lookups) == 3
    assert boundary.context_calls == 2


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("gate", "unavailable"),
        ("different", "conflicting_operation_id"),
    ],
)
def test_cas_loss_receipt_reread_fails_closed(boundary, monkeypatch, fault, reason):
    store = boundary.store
    arguments = boundary.request_fields()
    commit = store.commit

    def lose_commit(expected, record, receipt, audit):
        monkeypatch.setattr(store, "commit", commit)
        if fault == "different":
            boundary.adapter.invoke({**arguments, "request_id": "other"})
        else:
            store.current = replace(
                store.current, limits=replace(store.current.limits, revision="replacement")
            )
        assert not commit(expected, record, receipt, audit)
        if fault == "gate":
            boundary.enabled = False
        return False

    monkeypatch.setattr(store, "commit", lose_commit)
    with pytest.raises(GrantOperationError, match=reason):
        boundary.adapter.invoke(arguments)
    assert len(store.lookups) == (1 if fault == "gate" else 3)
    assert store.commit_calls == (2 if fault == "different" else 1)
    assert len(store.audit) == len(store.receipts) == (1 if fault == "different" else 0)
    assert boundary.context_calls == (2 if fault == "different" else 1)
    assert boundary.sink_calls == 0


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("current", None),
        ("account", "stale_account"),
        ("actor", "unauthorized"),
        ("requester", "unverified_session"),
        ("reviewer", "no_independent_reviewer"),
        ("launch", "unverified_launch"),
    ],
)
async def test_decision_cas_loss_rechecks_fresh_authority(boundary, fault, reason):
    boundary.request()
    store = boundary.store
    boundary.actor = store.current.reviewers[0]
    arguments = boundary.decide_fields()

    def win_then_change_authority():
        store.before_commit = None
        boundary.adapter.invoke(arguments)
        if fault == "account":
            store.generations[boundary.actor.key.principal_id] = "replacement"
        elif fault == "actor":
            boundary.proofs[boundary.actor.key.session_id].conversation.labels[
                TURN_LEVEL_CAP_LABEL
            ] = str(LEVEL_EDIT)
        elif fault == "requester":
            requester = store.current.requester
            store.current = replace(
                store.current,
                requester=replace(requester, role=replace(requester.role, id="other")),
            )
        elif fault == "reviewer":
            boundary.proofs[
                boundary.actor.key.session_id
            ].conversation.parent_conversation_id = store.current.requester.key.session_id
        elif fault == "launch":
            store.destination = replace(
                store.destination,
                host_launch=replace(store.destination.host_launch, runner_id="replacement"),
            )

    store.before_commit = win_then_change_authority
    delivery = AsyncMock()
    if reason is None:
        replay = await boundary.project_action(arguments, delivery)
        assert replay.receipt == store.receipts[arguments["operation_id"]]
        assert replay.delivery is None
    else:
        with pytest.raises(GrantOperationError, match=reason):
            await boundary.project_action(arguments, delivery)
    delivery.assert_not_awaited()
    assert len(store.lookups) == 4 and store.commit_calls == 3
    assert len(store.audit) == len(store.receipts) == 2
    assert boundary.context_calls == 3 and boundary.sink_calls == 0


@pytest.mark.parametrize("action", ["request", "ack", "recover_revoke"])
def test_attempt_bounds_receipt_reread_and_commit(boundary, action):
    verified, original, checked, _ = boundary.adapter._prepare("grant", "request-op")
    winner = boundary.request()
    store = boundary.store
    receipt = replace(winner.receipt, command=replace(winner.receipt.command, action=action))
    attempt = _Attempt(store, original, checked, boundary.adapter.visible, verified)
    assert attempt.lookup(store.key, checked.actor.key, "request-op") is checked
    reads = len(store.lookups)
    with pytest.raises(GrantOperationError, match="conditional_conflict"):
        attempt.lookup(store.key, checked.actor.key, "request-op")
    assert len(store.lookups) == reads
    assert attempt.commit(checked, store.record, receipt, store.audit[0]) is False
    assert attempt.committed is False and attempt.committed_record is None
    reads, writes = len(store.lookups), store.commit_calls
    if action == "request":
        assert attempt.lookup(store.key, checked.actor.key, "request-op").receipt == winner.receipt
        assert len(store.lookups) == reads + 1
    with pytest.raises(GrantOperationError, match="conditional_conflict"):
        attempt.lookup(store.key, checked.actor.key, "request-op")
    with pytest.raises(GrantOperationError, match="conditional_conflict"):
        attempt.commit(checked, store.record, receipt, store.audit[0])
    assert len(store.lookups) == reads + (action == "request")
    assert store.commit_calls == writes


@pytest.mark.parametrize("timeout", [False, True])
async def test_project_action_consumes_fresh_approval_before_await(boundary, timeout):
    boundary.request()
    boundary.actor = boundary.store.current.reviewers[0]
    arguments = boundary.decide_fields()

    async def observe(actor, key, operation_id, acknowledgement):
        assert not boundary.store.in_transaction
        saved = boundary.store.receipts[operation_id]
        assert len(boundary.store.audit) == 2 and acknowledgement == "project-ack"
        replay = await boundary.project_action(arguments, delivery, acknowledgement)
        assert replay.receipt == saved and replay.delivery is None
        if timeout:
            raise TimeoutError
        return replace(saved, confirmation="confirmed")

    delivery = AsyncMock(side_effect=observe)
    if timeout:
        with pytest.raises(TimeoutError):
            await boundary.project_action(arguments, delivery)
    result = await boundary.project_action(arguments, delivery)
    delivery.assert_awaited_once_with(
        AuthenticatedGrantActor(boundary.actor, "account-1", 0),
        boundary.store.key,
        "approve-op",
        "project-ack",
    )
    assert result.receipt.confirmation == "pending" and not result.retry_recommended
    assert result.delivery is None and boundary.sink_calls == 0


@pytest.mark.parametrize("fault", ["dependency", "same_id", "agent_id"])
async def test_project_action_requires_trusted_delivery_inputs(boundary, fault):
    arguments = boundary.request_fields()
    delivery = AsyncMock()
    if fault == "agent_id":
        arguments["ack_operation_id"] = "agent-ack"
    with pytest.raises(ValidationError if fault == "agent_id" else GrantOperationError):
        await boundary.project_action(
            arguments,
            None if fault == "dependency" else delivery,
            arguments["operation_id"] if fault == "same_id" else "project-ack",
        )
    delivery.assert_not_awaited()
    assert boundary.context_calls == 0 and boundary.store.lookups == []


@pytest.mark.parametrize("fault", ["gate", "unknown"])
async def test_project_action_refuses_delivery_after_commit_uncertainty(
    boundary, monkeypatch, fault
):
    boundary.request()
    boundary.actor = boundary.store.current.reviewers[0]
    commit = boundary.store.commit

    def commit_then_stop(*args):
        committed = commit(*args)
        if fault == "unknown":
            raise TimeoutError
        boundary.enabled = False
        return committed

    monkeypatch.setattr(boundary.store, "commit", commit_then_stop)
    delivery = AsyncMock()
    if fault == "gate":
        with pytest.raises(GrantOperationError, match="unavailable"):
            await boundary.project_action(boundary.decide_fields(), delivery)
    else:
        result = await boundary.project_action(boundary.decide_fields(), delivery)
        assert result.outcome == "unknown"
    delivery.assert_not_awaited()
    assert boundary.store.record.pending_operation == "approve-op"


@pytest.mark.parametrize("field", ["pending_operation", "intent", "latest"])
async def test_project_action_requires_exact_winning_approval(boundary, monkeypatch, field):
    boundary.request()
    boundary.actor = boundary.store.current.reviewers[0]
    commit = _Attempt.commit

    def commit_with_invalid_retained_record(attempt, *args):
        committed = commit(attempt, *args)
        record = attempt.committed_record
        value = "other" if field == "pending_operation" else None
        attempt.committed_record = replace(record, **{field: value})
        return committed

    monkeypatch.setattr(_Attempt, "commit", commit_with_invalid_retained_record)
    delivery = AsyncMock()
    await boundary.project_action(boundary.decide_fields(), delivery)
    delivery.assert_not_awaited()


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
        ("unsupported", "unsupported_capability"),
    ],
)
def test_current_operation_authority_and_refusals_are_preserved(boundary, fault, code):
    fields = boundary.request_fields()
    if fault == "actor":
        boundary.store.actors[boundary.actor.key] = boundary.store.current.reviewers[0]
    else:
        boundary.store.current = replace(
            boundary.store.current,
            provider=replace(boundary.store.current.provider, http_supported=False),
        )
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


@pytest.mark.parametrize("fault", ["grant", "gate", "audit", "lost_reply"])
def test_commit_races_have_only_receipt_reread_and_no_delivery(boundary, fault):
    def change():
        if fault == "grant":
            boundary.store.current = replace(
                boundary.store.current,
                limits=replace(boundary.store.current.limits, revision="replacement"),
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
    assert len(boundary.store.lookups) == (0 if fault == "gate" else 2 if fault == "grant" else 1)
    assert boundary.sink_calls == 0


async def test_outside_limit_refusal_and_denial_create_no_intent(boundary):
    with pytest.raises(GrantOperationError, match="outside_owner_limits"):
        boundary.adapter.invoke(
            boundary.request_fields(expires_at=boundary.store.current.now + timedelta(seconds=60))
        )
    boundary.request()
    boundary.actor = boundary.store.current.reviewers[0]
    delivery = AsyncMock()
    denied = await boundary.project_action(boundary.decide_fields(action="deny"), delivery)
    delivery.assert_not_awaited()
    assert denied.outcome == "denied"
    assert denied.receipt.status == "denied" and not denied.retry_recommended
    assert boundary.store.record.intent is None


@pytest.mark.parametrize("phase", ["pending", "denied", "expired_denied"])
@pytest.mark.parametrize("withdrawer", ["requester", "owner"])
async def test_renewal_denial_retains_original_withdrawal_without_extension_success(
    boundary, phase, withdrawer
):
    """Use synthetic portable confirmation and memory receipts without host bindings."""
    boundary.approve()
    _, original_reply = boundary.confirm()
    store = boundary.store
    original = store.record
    requester = store.current.requester
    reviewer = store.current.reviewers[0]
    store.current = replace(store.current, now=store.current.now + timedelta(seconds=1))
    boundary.actor = requester
    renewal = boundary.request_fields(
        operation_id="renewal-request",
        expected_revision=original.revision,
        request_id="renewal",
        previous_request_id=original.request.request_id,
        expires_at=original.request.expires_at + timedelta(seconds=1),
    )
    delivery = AsyncMock()
    renewed = await boundary.project_action(renewal, delivery, "renewal-request-ack")
    assert renewed.delivery is not None and not renewed.retry_recommended
    boundary.pending = renewed.delivery
    assert boundary.adapter.deliver(renewed.delivery).outcome == "accepted"
    assert boundary.sink_calls == 1 and len(boundary.accepted) == 1
    boundary.actor = reviewer
    denial = boundary.decide_fields(
        action="deny",
        operation_id="renewal-denial",
        request_id="renewal",
        expected_revision=store.record.revision,
    )
    before = (store.record, dict(store.receipts), store.commit_calls)
    with pytest.raises(GrantOperationError, match="stale_revision"):
        boundary.adapter.invoke({**denial, "expected_revision": original.revision})
    assert (store.record, store.receipts, store.commit_calls) == before
    denied = None
    if phase != "pending":
        denied = await boundary.project_action(denial, delivery, "renewal-denial-ack")
        assert denied.receipt.command.action == "deny"
        assert denied.receipt.status == "approved" and denied.receipt.confirmation == "pending"
        assert denied.delivery is None and not denied.retry_recommended
        delivery.assert_not_awaited()
        assert store.record.request == original.request
        assert store.record.intent == original.intent
        before = (store.record, dict(store.receipts), store.commit_calls)
        repeated = boundary.adapter.invoke(denial)
        assert repeated.receipt == denied.receipt
        assert repeated.delivery is None and not repeated.retry_recommended
        with pytest.raises(GrantOperationError, match="conflicting_operation_id"):
            boundary.adapter.invoke({**denial, "action": "approve"})
        assert (store.record, store.receipts, store.commit_calls) == before
        with pytest.raises(GrantOperationError, match="stale_pending_decision"):
            boundary.adapter.deliver(renewed.delivery)
    boundary.actor = requester
    before = (store.record, dict(store.receipts), store.commit_calls)
    replay = boundary.adapter.invoke(renewal)
    assert replay.receipt == renewed.receipt and replay.receipt.status == "requested"
    assert replay.delivery is None and not replay.retry_recommended
    assert (store.record, store.receipts, store.commit_calls) == before
    assert store.record.request_ids == original.request_ids | {"renewal"}
    assert store.record.first_requested_at == original.first_requested_at
    assert store.record.approval_intent == original.intent
    assert store.record.actual_expires_at == original.actual_expires_at
    assert store.record.last_acknowledged_version == original.last_acknowledged_version
    if phase == "expired_denied":
        store.current = replace(store.current, now=original.request.expires_at)
    boundary.reply = original_reply
    inspected = boundary.adapter.invoke({"action": "inspect", "grant_id": "grant"})
    assert inspected.inspection.actual_expires_at == original.actual_expires_at
    assert inspected.retry_recommended is (phase == "denied")
    if withdrawer == "owner":
        boundary.actor = GrantActor(
            FactoryCaller(store.current.project.user_id, store.current.project, LEVEL_MANAGE)
        )
    revision = store.record.revision
    reads, writes = len(store.lookups), store.commit_calls
    withdrawn = boundary.adapter.invoke(
        {
            "action": "revoke",
            "grant_id": "grant",
            "operation_id": "withdraw-original",
            "expected_revision": revision,
        }
    )
    assert withdrawn.receipt.status == "revoking" and not withdrawn.retry_recommended
    assert withdrawn.delivery is None
    assert len(store.lookups) == reads + 1 and store.commit_calls == writes + 1
    assert store.record.intent.request_id == original.request.request_id
    assert store.record.intent.expected_version == original.last_acknowledged_version
    assert store.record.intent.expires_at is None
    assert store.record.approval_intent == original.intent
    assert not boundary.adapter.invoke(
        {"action": "inspect", "grant_id": "grant"}
    ).retry_recommended
    before = (store.record, dict(store.receipts), store.commit_calls)
    boundary.actor = requester
    historical = boundary.adapter.invoke(renewal)
    assert historical.receipt == renewed.receipt
    assert historical.delivery is None and not historical.retry_recommended
    if denied is not None:
        boundary.actor = reviewer
        repeated = boundary.adapter.invoke(denial)
        assert repeated.receipt == denied.receipt
        assert repeated.delivery is None and not repeated.retry_recommended
        with pytest.raises(GrantOperationError, match="stale_pending_decision"):
            boundary.adapter.deliver(renewed.delivery)
        assert store.receipts[denial["operation_id"]] == denied.receipt
    assert (store.record, store.receipts, store.commit_calls) == before
    assert boundary.sink_calls == 1 and len(boundary.accepted) == 1
    if denied is not None:
        assert denied.outcome == "denied"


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
    boundary.binding = TrustedHostBinding(intent, change, intent.expires_at, host_clock_bound_us=0)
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
    # Confirmation uses synthetic verifier inputs, without a host or provider-version update.
    if fault != "pending":
        receipt, _ = boundary.confirm()
        assert receipt.confirmation == "confirmed"
    if fault == "missing":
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


def test_recovery_refuses_supplied_evidence_and_keeps_one_attempt_budget(boundary):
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
        "expected_provider_version": boundary.store.record.approval_intent.expected_version + 1,
    }
    with pytest.raises(GrantOperationError, match="unverified_recovery"):
        boundary.adapter.invoke(args)
    record = boundary.store.record
    intent = record.approval_intent
    generation = object()
    change = NetworkGrantChange(
        intent.destination.host_launch,
        intent.destination.destination,
        generation,
        intent.expected_version,
        130.0,
    )
    bound = TrustedHostBinding(intent, change, intent.expires_at, host_clock_bound_us=0)
    observed = NetworkGrantObservation(
        change.launch,
        change.destination,
        GrantSnapshot(generation, intent.expected_version + 1, 130.0, False),
        100.0,
        change,
        "grant",
        130.0,
        False,
    )
    boundary.recovery = TrustedRevokeEvidence(3, "revoke-op", bound, observed)
    before = boundary.store.record, dict(boundary.store.receipts), list(boundary.store.audit)
    reads, writes = len(boundary.store.lookups), boundary.store.commit_calls
    with pytest.raises(GrantOperationError, match=r"^unverified_recovery$"):
        boundary.adapter.invoke(args)
    assert (boundary.store.record, boundary.store.receipts, boundary.store.audit) == before
    assert len(boundary.store.lookups) == reads + 1 and boundary.store.commit_calls == writes
    assert boundary.sink_calls == 0


@pytest.mark.parametrize("phase", ["request", "approve", "renewal"])
@pytest.mark.parametrize(
    "fault,reason",
    [
        ("host", "host_clock_bound_unavailable"),
        ("project", "project_clock_bound_unavailable"),
        ("missing", "host_clock_bound_unavailable"),
        ("invalid", "invalid_clock_bound"),
        ("launch", "unverified_clock_provenance"),
    ],
)
def test_clock_provenance_refuses_before_grant_mutation(boundary, phase, fault, reason):
    fields = boundary.request_fields()
    if phase == "approve":
        boundary.request()
        boundary.actor = boundary.store.current.reviewers[0]
        fields = boundary.decide_fields()
    elif phase == "renewal":
        boundary.approve()
        receipt, _ = boundary.confirm()
        assert receipt.confirmation == "confirmed"
        prior = boundary.store.record.request
        boundary.store.current = replace(
            boundary.store.current, now=boundary.store.current.now + timedelta(seconds=1)
        )
        boundary.actor = boundary.store.current.requester
        fields = boundary.request_fields(
            operation_id="renewal",
            expected_revision=boundary.store.record.revision,
            request_id="renewed",
            previous_request_id=prior.request_id,
            expires_at=prior.expires_at + timedelta(seconds=1),
        )
    if fault == "host":
        boundary.clock = replace(boundary.clock, host_clock_bound_us=None)
    elif fault == "project":
        boundary.store.project_clock_bound_us = None
    elif fault == "missing":
        boundary.clock = None
    elif fault == "invalid":
        boundary.clock = replace(boundary.clock, host_clock_bound_us=True)
    else:
        target = boundary.clock.destination
        boundary.clock = replace(
            boundary.clock,
            destination=replace(target, launch=replace(target.launch, generation="old")),
        )
    before = (
        boundary.store.record,
        dict(boundary.store.receipts),
        list(boundary.store.audit),
        boundary.store.commit_calls,
    )
    reads = len(boundary.store.lookups)
    with pytest.raises(GrantOperationError, match=f"^{reason}$") as refused:
        boundary.adapter.invoke(fields)
    assert not refused.value.may_have_applied
    assert (
        boundary.store.record,
        boundary.store.receipts,
        boundary.store.audit,
        boundary.store.commit_calls,
    ) == before
    assert len(boundary.store.lookups) == reads + 1 and boundary.sink_calls == 0


@pytest.mark.parametrize("action", ["request", "approve"])
def test_clock_loss_does_not_reissue_an_existing_operation_receipt(boundary, action):
    first = boundary.request()
    fields = boundary.request_fields()
    if action == "approve":
        boundary.actor = boundary.store.current.reviewers[0]
        fields = boundary.decide_fields()
        first = boundary.adapter.invoke(fields)
    boundary.clock = None
    writes = boundary.store.commit_calls
    repeated = boundary.adapter.invoke(fields)
    assert repeated.receipt == first.receipt
    assert repeated.receipt.confirmation == "pending"
    assert repeated.delivery is None and not repeated.retry_recommended
    assert boundary.store.commit_calls == writes and boundary.sink_calls == 0


@pytest.mark.parametrize(
    "shortening_us,latest_offset_us,host_bound,confirmation,refusal",
    [
        (2, 0, 1, "confirmed", None),
        (0, 1, 1, "pending", "expiry_overrun"),
    ],
)
def test_verified_utc_reply_preserves_receipt_deadline_and_version(
    boundary, shortening_us, latest_offset_us, host_bound, confirmation, refusal
):
    boundary.approve()
    intent = boundary.store.record.intent
    boundary.clock = replace(boundary.clock, host_clock_bound_us=host_bound)
    receipt, boundary.reply = boundary.confirm(
        shortening_us=shortening_us, latest_offset_us=latest_offset_us, host_bound=host_bound
    )
    assert receipt.confirmation == confirmation and receipt.refusal == refusal
    assert receipt.may_have_applied and boundary.store.record.intent == intent
    assert boundary.store.record.last_acknowledged_version == (1 if refusal is None else 0)
    # The original provider snapshot remains untouched; only confirmed receipts advance versions.
    assert boundary.store.current.provider.version == 4
    reads, writes = len(boundary.store.lookups), boundary.store.commit_calls
    result = boundary.adapter.invoke({"action": "inspect", "grant_id": "grant"})
    assert result.inspection.confirmation == confirmation
    assert result.inspection.actual_expires_at == receipt.actual_expires_at
    assert result.inspection.requires_withdrawal is (refusal is not None)
    assert result.retry_recommended is (refusal is None)
    assert len(boundary.store.lookups) == reads + 1 and boundary.store.commit_calls == writes
    assert boundary.sink_calls == 0


@pytest.mark.parametrize("fault", ["missing", "launch", "bound", "invalid"])
def test_inspection_cannot_borrow_clock_trust_from_a_reply(boundary, fault):
    boundary.approve()
    _, boundary.reply = boundary.confirm()
    if fault == "missing":
        boundary.clock = None
    elif fault == "launch":
        target = boundary.clock.destination
        boundary.clock = replace(
            boundary.clock,
            destination=replace(target, launch=replace(target.launch, generation="old")),
        )
    else:
        boundary.clock = replace(
            boundary.clock, host_clock_bound_us=1 if fault == "bound" else False
        )
    before = (boundary.store.record, boundary.store.commit_calls)
    result = boundary.adapter.invoke({"action": "inspect", "grant_id": "grant"})
    assert result.inspection.confirmation == "unknown" and not result.retry_recommended
    assert (boundary.store.record, boundary.store.commit_calls) == before


@pytest.mark.parametrize("clock_loss", ["host", "project"])
def test_exact_authorized_withdrawal_without_utc_cannot_resend_or_restore_access(
    boundary, clock_loss
):
    """Exercise existing operations with their memory-only service, never a real host."""
    boundary.approve()
    store = boundary.store
    operations = GrantOperations(store)
    provider = GrantProvider(store.destination.host_launch, store.destination.destination)
    service = HostService(store, provider)
    approval = binding_for(store, service, deadline=130.0)
    reviewer = AuthenticatedGrantActor(boundary.actor, "account-1", 0)
    approved = operations.apply_pending(
        reviewer, store.key, "approve-op", "approval-ack", approval, service
    )
    assert approved.confirmation == "confirmed" and store.record.last_acknowledged_version == 1
    if clock_loss == "host":
        boundary.clock = replace(boundary.clock, host_clock_bound_us=None)
    else:
        store.project_clock_bound_us = None
    fields = {
        "action": "revoke",
        "grant_id": "grant",
        "operation_id": "withdraw",
        "expected_revision": store.record.revision,
    }
    # Clock loss cannot turn the reviewer into an authorized requester or human owner.
    with pytest.raises(GrantOperationError, match="cannot_revoke"):
        boundary.adapter.invoke(fields)
    boundary.actor = store.current.requester
    result = boundary.adapter.invoke(fields)
    assert result.receipt.status == "revoking" and not result.retry_recommended
    withdrawal = store.record.intent
    assert withdrawal.expected_version == withdrawal.last_acknowledged_version == 1
    binding = replace(
        binding_for(store, service), host_clock_bound_us=boundary.clock.host_clock_bound_us
    )
    actor = AuthenticatedGrantActor(boundary.actor, "account-1", 0)
    reads, writes = len(store.lookups), store.commit_calls
    pending = operations.apply_pending(
        actor, store.key, "withdraw", "withdrawal-ack", binding, service
    )
    assert len(store.lookups) == reads + 1 and store.commit_calls == writes + 1
    assert pending.confirmation == "pending" and pending.may_have_applied
    assert pending.refusal == f"{clock_loss}_clock_bound_unavailable"
    assert store.record.status == "revoking" and store.record.pending_operation == "withdraw"
    assert store.record.last_acknowledged_version == 1
    assert store.record.approval_intent == approval.intent
    assert approval.change.expires_at == 130.0
    boundary.binding = binding
    boundary.observation = provider.inspect(binding.change.launch, binding.change.destination)
    inspected = boundary.adapter.invoke({"action": "inspect", "grant_id": "grant"})
    assert inspected.inspection.confirmation == "pending"
    assert not inspected.retry_recommended and not inspected.inspection.revocation_complete
    before = (store.record, dict(store.receipts), store.commit_calls, len(service.calls))
    assert (
        operations.apply_pending(
            actor, store.key, "withdraw", "withdrawal-ack", binding, service, retry=True
        )
        == pending
    )
    boundary.clock = replace(boundary.clock, host_clock_bound_us=0)
    store.project_clock_bound_us = 0
    trusted_binding = replace(binding, host_clock_bound_us=0)
    with pytest.raises(GrantOperationError, match="withdrawal_required"):
        operations.apply_pending(
            actor, store.key, "withdraw", "another-ack", trusted_binding, service
        )
    closure = portable_confirmation(withdrawal)
    with pytest.raises(GrantOperationError, match="withdrawal_required"):
        operations.confirm(actor, store.key, "withdraw", "late-ack", closure)
    boundary.binding = boundary.observation = None
    boundary.reply = closure
    restored = boundary.adapter.invoke({"action": "inspect", "grant_id": "grant"})
    assert restored.inspection.confirmation == "pending" and not restored.retry_recommended
    assert not restored.inspection.effective and not restored.inspection.revocation_complete
    assert (store.record, store.receipts, store.commit_calls, len(service.calls)) == before
    assert service.calls == [approval.change, binding.change] and not service.inspection_calls
    assert boundary.sink_calls == 0
