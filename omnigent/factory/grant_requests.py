"""Unregistered Factory grant adapter over injected authentication and operations.

No authentication, persistence, transport or enforcement is implemented here.
All trusted inputs must be fetched by the owning boundary for each invocation.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Annotated, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryAuthority
from omnigent.host.network_control import NetworkDestination, NetworkGrantObservation
from omnigent.planes.grant_decisions import (
    ActorKey,
    GrantActor,
    GrantApproval,
    GrantRequest,
    _authority_error,
    _current_actor,
    _eligible_reviewer,
    decide_grant,
)
from omnigent.planes.grant_operations import (
    AuthenticatedGrantActor,
    GrantAudit,
    GrantCommand,
    GrantDestination,
    GrantInspection,
    GrantKey,
    GrantLookup,
    GrantOperationError,
    GrantOperations,
    GrantReceipt,
    GrantRecord,
    GrantStore,
    TrustedGrantConfirmation,
    TrustedHostBinding,
    TrustedRevokeEvidence,
    _clock_refusal,
    _policy_context,
)
from omnigent.server.factory_turn_cap import effective_level_cap
from omnigent.server.feature_flags import deployment_gate_enabled
from omnigent.server.mcp_identity import _TURN_ACTOR_LABEL, session_turn_user
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

MAX_REVIEWER_CANDIDATES = 5
REQUIRED_SESSION_LABELS = frozenset(
    {
        _TURN_ACTOR_LABEL,
        TURN_LEVEL_CAP_LABEL,
        FORWARDED_INPUT_CAP_LABEL,
        PROJECT_IDENTITY_LABEL_KEY,
        CLOSED_LABEL_KEY,
    }
)
type Identifier = Annotated[str, Field(min_length=1, max_length=128)]


class _Reference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    grant_id: Identifier


class _Mutation(_Reference):
    operation_id: Identifier
    expected_revision: Annotated[int, Field(ge=0)]


class RequestGrant(_Mutation):
    action: Literal["request"]
    request_id: Identifier
    destination: NetworkDestination
    requested_at: AwareDatetime
    expires_at: AwareDatetime
    previous_request_id: Identifier | None = None


class DecideGrant(_Mutation):
    action: Literal["approve", "deny"]
    request_id: Identifier


class RevokeGrant(_Mutation):
    action: Literal["revoke"]


class RecoverGrant(_Mutation):
    action: Literal["recover_revoke"]
    expected_pending_operation: Identifier
    expected_provider_version: Annotated[int, Field(ge=0)]


class InspectGrant(_Reference):
    action: Literal["inspect"]


_INPUT = TypeAdapter(
    Annotated[
        RequestGrant | DecideGrant | RevokeGrant | RecoverGrant | InspectGrant,
        Field(discriminator="action"),
    ]
)


@dataclass(frozen=True)
class GrantSession:
    """Verified runner and credential binding with explicitly fetched cap labels.

    An absent label is meaningful only when listed in loaded_label_keys. Missing
    provenance refuses the actor rather than treating an unread cap as uncapped.
    """

    conversation: Conversation
    credential_owner: str
    runner_id: str
    loaded_label_keys: frozenset[str] = frozenset()
    policy_actor: Mapping[str, str] | None = None


@dataclass(frozen=True)
class PendingGrantDelivery:
    key: GrantKey
    operation_id: str
    revision: int
    request_id: str
    recipient: ActorKey

    @property
    def stable_key(self) -> tuple[object, ...]:
        return (
            "factory-grant",
            self.key.workspace_id,
            self.key.project_id,
            self.key.grant_id,
            self.operation_id,
            self.request_id,
            self.recipient,
        )


@dataclass(frozen=True)
class TrustedGrantClock:
    """Retained launch-owner guarantee for this exact trusted target, never request input."""

    destination: GrantDestination
    host_clock_bound_us: int | None = None


@dataclass(frozen=True)
class VerifiedGrantContext:
    """Boundary-owned, current inputs, never request arguments or saved authority.

    Pending delivery is a trusted frozen reference, not proof from a notification
    reply. A future owning outbox must persist it; the operation store does not.
    """

    authenticated: AuthenticatedGrantActor
    sessions: tuple[GrantSession, ...]
    pending: PendingGrantDelivery | None = None
    binding: TrustedHostBinding | None = None
    observation: NetworkGrantObservation | None = None
    recovery: TrustedRevokeEvidence | None = None
    clock: TrustedGrantClock | None = None
    reply: TrustedGrantConfirmation | None = None


class GrantDeliverySink(Protocol):
    def __call__(self, delivery: PendingGrantDelivery) -> bool | None:
        """Test-only post-commit sink; acceptance never grants permission."""
        ...


@dataclass(frozen=True)
class GrantAdapterResult:
    outcome: Literal[
        "recorded", "denied", "inspected", "accepted", "pending", "unknown", "unsupported"
    ]
    receipt: GrantReceipt | None = None
    inspection: GrantInspection | None = None
    delivery: PendingGrantDelivery | None = None

    @property
    def retry_recommended(self) -> bool:
        return bool(
            self.inspection
            and self.inspection.confirmation == "confirmed"
            and self.inspection.effective
        )


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise GrantOperationError(code)


def _session(actor: GrantActor, verified: VerifiedGrantContext) -> GrantSession:
    matches = [s for s in verified.sessions if s.conversation.id == actor.key.session_id]
    _require(len(matches) == 1, "unverified_session")
    return matches[0]


def _actor(actor: GrantActor, verified: VerifiedGrantContext) -> GrantActor:
    if actor.key.session_id is None:
        return actor
    proof = _session(actor, verified)
    source, caller = proof.conversation, actor.caller
    _require(proof.loaded_label_keys >= REQUIRED_SESSION_LABELS, "unverified_cap")
    _require(
        not source.archived
        and not is_session_closed(source.labels, source.title, conversation_id=source.id)
        and source.project_id == caller.project.id
        and bool(source.runner_id and source.root_conversation_id)
        and source.runner_id == proof.runner_id
        and bool(proof.credential_owner)
        and proof.credential_owner == caller.principal_id
        and actor.role is not None
        and source.labels.get(PROJECT_IDENTITY_LABEL_KEY) == actor.role.id,
        "unverified_session",
    )
    cap = effective_level_cap(source.labels, forwarded=True, actor=proof.policy_actor)
    if caller.level_cap is not None:
        cap = caller.level_cap if cap is None else min(cap, caller.level_cap)
    user = session_turn_user(source, proof.credential_owner)
    _require(
        user == caller.user_id and (proof.policy_actor or {}).get("run_as", user) == user,
        "stale_turn_actor",
    )
    return replace(
        actor,
        caller=replace(
            caller,
            user_id=user,
            authority=FactoryAuthority(proof.credential_owner),
            level=min(caller.level, cap) if cap is not None else caller.level,
            level_cap=cap,
        ),
    )


def _independent(
    candidate: GrantActor, requester: GrantActor, verified: VerifiedGrantContext
) -> bool:
    if (
        not candidate.key.principal_id
        or candidate.key.principal_id == requester.key.principal_id
        or candidate.key.role_id == requester.key.role_id
        or candidate.key.session_id is None
    ):
        return False
    if requester.key.session_id is None:
        return True
    source = _session(requester, verified).conversation
    reviewer = _session(candidate, verified).conversation
    source_tree = {source.id, source.root_conversation_id, source.parent_conversation_id} - {None}
    reviewer_tree = {
        reviewer.id,
        reviewer.root_conversation_id,
        reviewer.parent_conversation_id,
    } - {None}
    return not bool(source_tree & reviewer_tree)


def _checked_lookup(original: GrantLookup, verified: VerifiedGrantContext) -> GrantLookup:
    current = original.current
    _require(len(current.reviewers) <= MAX_REVIEWER_CANDIDATES, "reviewer_bound")
    target = original.destination
    accountable = [
        session.conversation
        for session in verified.sessions
        if session.conversation.id == current.accountable_role.active_session_id
    ]
    _require(len(accountable) == 1 and target is not None, "unverified_launch")
    source = accountable[0]
    assert target is not None
    _require(
        source.project_id == current.project.id
        and source.labels.get(PROJECT_IDENTITY_LABEL_KEY) == current.accountable_role.id
        and not source.archived
        and not is_session_closed(source.labels, source.title, conversation_id=source.id)
        and (source.id, source.runner_id, source.host_id)
        == (
            target.host_launch.session_id,
            target.host_launch.runner_id,
            target.host_launch.host_id,
        ),
        "unverified_launch",
    )
    requester = _actor(current.requester, verified)
    reviewers = []
    for candidate in current.reviewers:
        try:
            rebuilt = _actor(candidate, verified)
            if _independent(rebuilt, requester, verified):
                reviewers.append(rebuilt)
        except (GrantOperationError, OmnigentError):
            continue
    return replace(
        original,
        actor=_actor(original.actor, verified),
        current=replace(current, requester=requester, reviewers=tuple(reviewers)),
    )


class _Attempt:
    """One frozen lookup/CAS, with one receipt-only reread after a CAS loss."""

    def __init__(
        self,
        store: GrantStore,
        original: GrantLookup,
        checked: GrantLookup,
        enabled: Callable[[], bool],
        verified: VerifiedGrantContext,
    ) -> None:
        self.store, self.original, self.checked = store, original, checked
        self.enabled = enabled
        self.verified = verified
        self.used = False
        self.operation_id: str | None = None
        self.commit_called = False
        self.committed: bool | None = None
        self.committed_record: GrantRecord | None = None
        self.receipt_lookup_available = False

    def lookup(self, key: GrantKey, actor: ActorKey, operation_id: str) -> GrantLookup:
        _require(self.enabled(), "unavailable")
        _require(
            key == self.checked.key and actor == self.checked.actor.key and bool(operation_id),
            "actor_mismatch",
        )
        if self.used:
            _require(
                self.receipt_lookup_available and operation_id == self.operation_id,
                "conditional_conflict",
            )
            self.receipt_lookup_available = False
            self.checked = _checked_lookup(
                self.store.lookup(key, actor, operation_id), self.verified
            )
            return self.checked
        self.used = True
        self.operation_id = operation_id
        return self.checked

    def commit(
        self, expected: GrantLookup, record: GrantRecord, receipt: GrantReceipt, audit: GrantAudit
    ) -> bool:
        _require(self.used and not self.commit_called, "conditional_conflict")
        _require(
            expected == self.checked and receipt.command.operation_id == self.operation_id,
            "stale_lookup",
        )
        _require(self.enabled(), "unavailable")
        self.commit_called = True
        if receipt.command.action in ("request", "approve"):
            clock = self.verified.clock
            refusal = _clock_refusal(
                clock.host_clock_bound_us if clock is not None else None,
                self.checked.project_clock_bound_us,
            )
            _require(refusal is None, refusal or "unverified_clock_provenance")
            _require(
                clock is not None and clock.destination == self.checked.destination,
                "unverified_clock_provenance",
            )
        self.committed = self.store.commit(self.original, record, receipt, audit)
        if self.committed:
            self.committed_record = record
        else:
            self.receipt_lookup_available = receipt.command.action not in ("ack", "recover_revoke")
        return self.committed


class FactoryGrantAdapter:
    def __init__(
        self,
        store: GrantStore,
        context: Callable[[], VerifiedGrantContext],
        *,
        enabled: Callable[[], bool] | None = None,
        sink: GrantDeliverySink | None = None,
    ) -> None:
        self._store, self._context, self._enabled, self._sink = store, context, enabled, sink

    def visible(self) -> bool:
        return (
            self._store is not None
            and self._enabled is not None
            and deployment_gate_enabled(self._enabled, "factory_grant_adapter")
        )

    def _prepare(
        self, grant_id: str, operation_id: str
    ) -> tuple[VerifiedGrantContext, GrantLookup, GrantLookup, AuthenticatedGrantActor]:
        _require(self.visible(), "unavailable")
        verified = self._context()
        _require(len(verified.sessions) <= MAX_REVIEWER_CANDIDATES + 2, "session_bound")
        authenticated = verified.authenticated
        supplied = _actor(authenticated.actor, verified)
        _require(
            type(authenticated.workspace_id) is int and authenticated.workspace_id >= 0,
            "workspace_mismatch",
        )
        _require(_current_actor(supplied, supplied.caller.project), "unauthorized")
        key = GrantKey(authenticated.workspace_id, supplied.caller.project.id, grant_id)
        _require(self.visible(), "unavailable")
        original = self._store.lookup(key, supplied.key, operation_id)
        checked = _checked_lookup(original, verified)
        return verified, original, checked, replace(authenticated, actor=supplied)

    def invoke(self, arguments: Mapping[str, object]) -> GrantAdapterResult:
        return self._invoke(arguments)

    async def _invoke_project_action(
        self,
        arguments: Mapping[str, object],
        *,
        ack_operation_id: str,
        apply_pending: Callable[
            [AuthenticatedGrantActor, GrantKey, str, str], Awaitable[GrantReceipt | None]
        ]
        | None = None,
    ) -> GrantAdapterResult:
        """Inert trusted project action; no delivery right escapes this invocation."""
        _require(self.visible() and apply_pending is not None, "unavailable")
        _require(
            isinstance(ack_operation_id, str)
            and 0 < len(ack_operation_id) <= 128
            and ack_operation_id != arguments.get("operation_id"),
            "invalid_acknowledgement_id",
        )
        pending: tuple[AuthenticatedGrantActor, GrantKey, str] | None = None

        def capture(actor: AuthenticatedGrantActor, key: GrantKey, operation_id: str) -> None:
            nonlocal pending
            pending = actor, key, operation_id

        result = self._invoke(arguments, on_approval=capture)
        if pending is not None:
            actor, key, operation_id = pending
            pending = None
            _require(self.visible(), "unavailable")
            assert apply_pending is not None
            await apply_pending(actor, key, operation_id, ack_operation_id)
        return result

    def _invoke(
        self,
        arguments: Mapping[str, object],
        *,
        on_approval: Callable[[AuthenticatedGrantActor, GrantKey, str], None] | None = None,
    ) -> GrantAdapterResult:
        _require(self.visible(), "unavailable")
        data = _INPUT.validate_python(arguments)
        operation_id = "inspect" if isinstance(data, InspectGrant) else data.operation_id
        try:
            verified, original, found, authenticated = self._prepare(data.grant_id, operation_id)
            attempt = _Attempt(self._store, original, found, self.visible, verified)
            operations = GrantOperations(attempt)
            if isinstance(data, InspectGrant):
                clock = verified.clock
                trusted = bool(
                    clock is not None
                    and clock.destination == found.destination
                    and _clock_refusal(clock.host_clock_bound_us, found.project_clock_bound_us)
                    is None
                )
                host_bound = clock.host_clock_bound_us if clock is not None else None
                binding, reply = verified.binding, verified.reply
                if binding is not None and (
                    not trusted or binding.host_clock_bound_us != host_bound
                ):
                    binding = replace(binding, host_clock_bound_us=None)
                if reply is not None and (not trusted or reply.host_clock_bound_us != host_bound):
                    reply = replace(reply, host_clock_bound_us=None)
                return GrantAdapterResult(
                    "inspected",
                    inspection=operations.inspect(
                        authenticated, found.key, binding, verified.observation, reply=reply
                    ),
                )
            request, delivery = None, None
            if isinstance(data, RequestGrant):
                _require(found.destination is not None, "unverified_destination")
                assert found.destination is not None
                _require(data.destination == found.destination.destination, "destination_mismatch")
                current = _policy_context(found)
                request = GrantRequest(
                    found.key.project_id,
                    found.key.grant_id,
                    data.request_id,
                    authenticated.actor.key,
                    current.accountable_role.id,
                    current.accountable_role.active_session_id or "",
                    current.provider.launch,
                    current.provider.version,
                    current.limits.revision,
                    found.destination.capability,
                    data.requested_at,
                    data.expires_at,
                    data.previous_request_id,
                )
                if found.receipt and found.receipt.command.request:
                    request = replace(
                        found.receipt.command.request,
                        request_id=data.request_id,
                        requested_at=data.requested_at,
                        expires_at=data.expires_at,
                        previous_request_id=data.previous_request_id,
                    )
                approval = decide_grant(request, current)
                if isinstance(approval, GrantApproval):
                    delivery = PendingGrantDelivery(
                        found.key,
                        data.operation_id,
                        data.expected_revision + 1,
                        data.request_id,
                        approval.issuer,
                    )
            if isinstance(data, DecideGrant):
                _require(verified.pending is not None, "unverified_pending_decision")
                assert verified.pending is not None
                _require(
                    verified.pending.recipient == authenticated.actor.key
                    and data.request_id == verified.pending.request_id,
                    "wrong_decision_session",
                )
                self._pending(found, verified.pending, replay=original.receipt is not None)
            command = GrantCommand(
                found.key,
                data.operation_id,
                authenticated.actor.key,
                data.action,
                data.expected_revision,
                request,
                expected_pending_operation=data.expected_pending_operation
                if isinstance(data, RecoverGrant)
                else None,
                expected_provider_version=data.expected_provider_version
                if isinstance(data, RecoverGrant)
                else None,
            )
            _require(verified.recovery is None, "unverified_recovery")
            receipt = operations.execute(authenticated, command)
            if attempt.committed is False and isinstance(data, DecideGrant):
                assert verified.pending is not None
                self._pending(attempt.checked, verified.pending, replay=True)
            record = attempt.committed_record
            if (
                on_approval is not None
                and attempt.committed is True
                and receipt.command.action == "approve"
                and record is not None
                and record.status == "approved"
                and isinstance(record.latest, GrantApproval)
                and record.latest.request == record.request
                and record.intent is not None
                and record.intent == record.approval_intent
                and record.intent.destination == record.destination
                and record.intent.expires_at == record.latest.request.expires_at
                and record.key == record.intent.key == command.key
                and record.pending_operation == record.intent.operation_id == command.operation_id
                and record.intent.request_id == record.latest.request.request_id
            ):
                attempt.committed_record = None
                on_approval(authenticated, record.key, command.operation_id)
            return GrantAdapterResult(
                "denied" if receipt.command.action == "deny" else "recorded",
                receipt=receipt,
                delivery=delivery if attempt.committed else None,
            )
        except NotImplementedError:
            return GrantAdapterResult("unsupported")
        except (TimeoutError, ConnectionError):
            return GrantAdapterResult("unknown")

    @staticmethod
    def _pending(
        found: GrantLookup, delivery: PendingGrantDelivery, *, replay: bool = False
    ) -> None:
        record = found.record
        _require(
            record is not None and record.key == delivery.key,
            "stale_pending_decision",
        )
        assert record is not None
        if replay:
            receipt = found.receipt
            assert receipt is not None
            _require(receipt.command.action in ("approve", "deny"), "conflicting_operation_id")
            _require(
                receipt.command.key == delivery.key
                and receipt.command.expected_revision == delivery.revision
                and receipt.revision == delivery.revision + 1
                and delivery.request_id in record.request_ids,
                "stale_pending_decision",
            )
            reason = _authority_error(record.request, found.current)
            _require(reason is None, reason or "authority_lost")
            _require(
                any(
                    candidate.key == delivery.recipient
                    and _eligible_reviewer(candidate, found.current)
                    for candidate in found.current.reviewers
                ),
                "no_independent_reviewer",
            )
            # Operations reauthorize the caller and match the exact stored command.
            return
        _require(
            record.status == "requested"
            and record.revision == delivery.revision
            and record.request.request_id == delivery.request_id,
            "stale_pending_decision",
        )
        approval = decide_grant(
            record.request, _policy_context(found), reviewer_role_id=delivery.recipient.role_id
        )
        _require(
            isinstance(approval, GrantApproval) and approval.issuer == delivery.recipient,
            "no_independent_reviewer",
        )

    def deliver(self, delivery: PendingGrantDelivery) -> GrantAdapterResult:
        _require(self.visible(), "unavailable")
        try:
            verified, original, found, authenticated = self._prepare(
                delivery.key.grant_id, delivery.operation_id
            )
            # Reuse operation authorization without mutating or probing a host.
            GrantOperations(
                _Attempt(self._store, original, found, self.visible, verified)
            ).inspect(authenticated, found.key)
            self._pending(found, delivery)
            _require(
                found.receipt is not None
                and found.receipt.command.action == "request"
                and found.receipt.command.operation_id == delivery.operation_id
                and found.receipt.revision == delivery.revision,
                "uncommitted_delivery",
            )
            _require(self.visible(), "unavailable")
            if self._sink is None:
                return GrantAdapterResult("unsupported")
            accepted = self._sink(delivery)
            return GrantAdapterResult("accepted" if accepted is True else "pending")
        except NotImplementedError:
            return GrantAdapterResult("unsupported")
        except (TimeoutError, ConnectionError):
            return GrantAdapterResult("unknown")
