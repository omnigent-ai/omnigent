"""Inert project-owned grant operations; no store, auth, RPC or runtime wiring.

Only an authenticated boundary may construct actors and trusted lookup inputs.
The store must commit authority predicates, the grant CAS and its receipt/audit
atomically. Host delivery is a separate, explicitly invoked service contract.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Literal, Protocol

from omnigent.entities.project import is_project_owner
from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlLaunch,
    NetworkDestination,
    NetworkGrantChange,
    NetworkGrantObservation,
    change_confirmed,
)
from omnigent.planes.grant_decisions import (
    AccessAssessment,
    ActorKey,
    Capability,
    GrantActor,
    GrantApproval,
    GrantRefusal,
    GrantRequest,
    HttpCapability,
    LaunchIdentity,
    TrustedGrantContext,
    _current_actor,
    assess_access,
    decide_grant,
)
from omnigent.server.auth import LEVEL_EDIT, level_satisfies

MAX_REQUEST_IDS = 32
MAX_REVIEWERS = 6
MAX_EXPIRY_SHORTENING_US = 2_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
type GrantStatus = Literal["requested", "approved", "denied", "revoking", "revoked"]
type GrantAction = Literal["request", "approve", "deny", "revoke", "recover_revoke", "ack"]


class GrantOperationError(ValueError):
    """A fixed, non-secret refusal code."""

    def __init__(self, code: str, *, may_have_applied: bool = False) -> None:
        super().__init__(code)
        self.may_have_applied = may_have_applied


@dataclass(frozen=True)
class ExpiryComparison:
    actual_expires_at: datetime | None
    refusal: str | None = None


def _utc_us(value: datetime) -> int:
    if value.utcoffset() is None:
        raise ValueError("UTC expiry requires an aware datetime")
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _clock_refusal(host_bound_us: int | None, project_bound_us: int | None) -> str | None:
    if host_bound_us is None:
        return "host_clock_bound_unavailable"
    if project_bound_us is None:
        return "project_clock_bound_unavailable"
    if (
        type(host_bound_us) is not int
        or type(project_bound_us) is not int
        or host_bound_us < 0
        or project_bound_us < 0
    ):
        return "invalid_clock_bound"
    return None


def _clock_tolerance(host_bound_us: int | None, project_bound_us: int | None) -> int | None:
    """Total shortening in microseconds, including one rounding allowance."""
    if _clock_refusal(host_bound_us, project_bound_us):
        return None
    assert host_bound_us is not None and project_bound_us is not None
    return min(MAX_EXPIRY_SHORTENING_US, 2 * (host_bound_us + project_bound_us) + 1)


def compare_grant_expiry(
    approved: datetime,
    earliest_expiry_us: Decimal | int | None,
    latest_expiry_us: Decimal | int | None,
    now: datetime,
    *,
    host_clock_bound_us: int | None,
    project_clock_bound_us: int | None,
) -> ExpiryComparison:
    """Compare a verified UTC window; floor its earliest expiry, never extend it.

    Producers must validate clock provenance and derive both UTC bounds. This
    pure comparison supplies no clock guarantees or host-to-project mapping.
    """
    tolerance = _clock_tolerance(host_clock_bound_us, project_clock_bound_us)
    if tolerance is None:
        return ExpiryComparison(None, _clock_refusal(host_clock_bound_us, project_clock_bound_us))
    if type(earliest_expiry_us) not in (int, Decimal) or type(latest_expiry_us) not in (
        int,
        Decimal,
    ):
        return ExpiryComparison(None, "unverified_expiry")
    assert earliest_expiry_us is not None and latest_expiry_us is not None
    earliest, latest = Decimal(earliest_expiry_us), Decimal(latest_expiry_us)
    if not earliest.is_finite() or not latest.is_finite() or earliest > latest:
        return ExpiryComparison(None, "unverified_expiry")
    try:
        actual_us = int(earliest.to_integral_value(rounding=ROUND_FLOOR))
        actual = _EPOCH + timedelta(microseconds=actual_us)
        approved_us, now_us = _utc_us(approved), _utc_us(now)
    except (OverflowError, ValueError):
        return ExpiryComparison(None, "unverified_expiry")
    if latest > approved_us:
        return ExpiryComparison(actual, "expiry_overrun")
    if approved_us - actual_us > tolerance:
        return ExpiryComparison(actual, "expiry_outside_tolerance")
    if actual_us <= now_us:
        return ExpiryComparison(actual, "expired_grant")
    return ExpiryComparison(actual)


@dataclass(frozen=True)
class GrantKey:
    workspace_id: int
    project_id: str
    grant_id: str


@dataclass(frozen=True)
class AuthenticatedGrantActor:
    """Current authentication input, never saved or captured for deferred work."""

    actor: GrantActor
    account_generation: str | None
    workspace_id: int


@dataclass(frozen=True)
class GrantDestination:
    """Trusted current launch and exact destination, resolved outside the sandbox."""

    launch: LaunchIdentity
    host_launch: NetworkControlLaunch
    destination: NetworkDestination
    capability: Capability


@dataclass(frozen=True)
class NetworkIntent:
    key: GrantKey
    operation_id: str
    request_id: str
    destination: GrantDestination
    expected_version: int
    expires_at: datetime | None
    last_acknowledged_version: int = 0


@dataclass(frozen=True)
class TrustedHostBinding:
    """Trusted exact binding; supplies, never derives, host generation and deadline.

    For grants, bound_expires_at is at most the approved deadline minus the full
    host plus project clock uncertainty supplied by the trusted inputs.
    A future launch owner must verify both clocks and generation identities.
    This value is local and transient; it is never a durable or wire encoding.
    """

    intent: NetworkIntent
    change: NetworkGrantChange
    # Trusted nominal UTC deadline; uncertainty is supplied separately.
    bound_expires_at: datetime | None = None
    host_clock_bound_us: int | None = None


@dataclass(frozen=True)
class TrustedGrantConfirmation:
    """One authenticated operation reply, constructed only by a trusted verifier.

    Clock bounds must come from retained launch evidence, never agent input.
    Portable verifiers supply the conservative UTC window; no extra read is needed.
    """

    intent: NetworkIntent
    version: int
    state: Literal["enforced", "removed", "unknown"]
    earliest_expiry_us: Decimal | int | None
    latest_expiry_us: Decimal | int | None
    host_clock_bound_us: int | None
    independently_authorized: bool = False


@dataclass(frozen=True)
class TrustedRevokeEvidence:
    """Fresh launch-owner observation obtained outside the store transaction.

    Bind the probe to this pending revision/operation and the original approval.
    Host clock values and object identities remain transient, never persisted.
    """

    revision: int
    pending_operation: str
    approval: TrustedHostBinding
    observation: NetworkGrantObservation


@dataclass(frozen=True)
class _VerifiedRevokeEvidence:
    """Fresh portable removal proof from the authenticated verifier."""

    revision: int
    pending_operation: str
    approval: NetworkIntent
    provider_version: int
    expected_record: GrantRecord
    project_clock_bound_us: int
    attempt_is_current: Callable[[], bool]


@dataclass(frozen=True)
class GrantInspection(AccessAssessment):
    confirmation: Literal["pending", "unknown", "confirmed"] = "unknown"
    pending_operation: str | None = None
    actual_expires_at: datetime | None = None
    requires_withdrawal: bool = False


@dataclass(frozen=True)
class GrantRecord:
    key: GrantKey
    revision: int
    status: GrantStatus
    request: GrantRequest
    destination: GrantDestination
    first_requested_at: datetime
    request_ids: frozenset[str]
    latest: GrantApproval | None = None
    intent: NetworkIntent | None = None
    pending_operation: str | None = None
    approval_intent: NetworkIntent | None = None
    last_acknowledged_version: int = 0
    actual_expires_at: datetime | None = None
    requires_withdrawal: bool = False
    last_acknowledged_approval: GrantApproval | None = None
    last_acknowledged_intent: NetworkIntent | None = None


@dataclass(frozen=True)
class GrantCommand:
    key: GrantKey
    operation_id: str
    actor: ActorKey
    action: GrantAction
    expected_revision: int
    request: GrantRequest | None = None
    confirmed_intent: NetworkIntent | None = None
    expected_pending_operation: str | None = None
    expected_provider_version: int | None = None
    confirmed_reply: TrustedGrantConfirmation | None = None


@dataclass(frozen=True)
class GrantReceipt:
    command: GrantCommand
    revision: int
    status: GrantStatus
    confirmation: Literal["pending", "confirmed"] = "pending"
    actual_expires_at: datetime | None = None
    refusal: str | None = None
    may_have_applied: bool = False


@dataclass(frozen=True)
class GrantAudit:
    key: GrantKey
    operation_id: str
    actor: ActorKey
    action: GrantAction
    revision: int
    at: datetime


@dataclass(frozen=True)
class GrantLookup:
    """One bounded indexed lookup, including eligible roles and the latest grant.

    account_generations contains the keyed current generations for every actor
    whose authority is used. None is valid only for verified external identities.
    """

    key: GrantKey
    current: TrustedGrantContext
    actor: GrantActor
    account_generations: tuple[tuple[str, str | None], ...]
    destination: GrantDestination | None
    record: GrantRecord | None = None
    receipt: GrantReceipt | None = None
    pending_receipt: GrantReceipt | None = None
    project_clock_bound_us: int | None = None


class GrantStore(Protocol):
    """No implementation until the separately approved additive storage rollout."""

    def lookup(self, key: GrantKey, actor: ActorKey, operation_id: str) -> GrantLookup:
        """One fixed-key lookup; at most six eligible reviewers, no member listing.

        SQL uses LIMIT MAX_REVIEWERS + 1; refuse overflow, never truncate authority.
        Resolve owner/policy, role bindings, principal shares/account generations,
        destination, latest request and keyed receipt. Missing proof fails closed.
        Project clock bounds are explicit trusted inputs, with no fallback source.
        """
        ...

    def commit(
        self, expected: GrantLookup, record: GrantRecord, receipt: GrantReceipt, audit: GrantAudit
    ) -> bool:
        """Return only after commit. Recheck authority and perform CAS plus audit.

        Creation has the same keyed authority predicates as update. Update matches
        PK, revision, status, pending operation and generation. Recheck project
        owner/policy, principal level/share, every account generation and each role's
        active session against expected. Require verifiable transactional authority.
        Check rowcount before inserting the unique operation receipt and audit.
        Zero rows or PK/operation conflict rolls back everything and returns False.
        No host calls, auth-context capture, cache effects or partial receipts.
        """
        ...


class ApplySandboxNetworkChange(Protocol):
    """Future service-identity call, routed by host ID to the runner tunnel owner.

    Plane all uses this contract in process. UNIMPLEMENTED raises
    NotImplementedError; ambiguous replies return None or raise a connection error.
    Never fall back to a local host or a saved caller.
    """

    def apply_sandbox_network_change(
        self, intent: NetworkIntent, binding: TrustedHostBinding
    ) -> NetworkGrantObservation | None:
        """One explicit attempt; at most one inspection, with no automatic retries."""
        ...

    def inspect_sandbox_network_change(
        self, intent: NetworkIntent, binding: TrustedHostBinding
    ) -> NetworkGrantObservation | None:
        """One explicit retry inspection; never mutate or retarget the saved intent."""
        ...


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise GrantOperationError(code)


def _lookup(
    store: GrantStore, actor: AuthenticatedGrantActor, key: GrantKey, operation_id: str
) -> GrantLookup:
    supplied = actor.actor
    _require(bool(key.project_id and key.grant_id and operation_id), "missing_key")
    _require(
        type(key.workspace_id) is int
        and key.workspace_id >= 0
        and actor.workspace_id == key.workspace_id,
        "workspace_mismatch",
    )
    _require(supplied.caller.project.id == key.project_id, "project_mismatch")
    _require(_current_actor(supplied, supplied.caller.project), "unauthorized")
    found = store.lookup(key, supplied.key, operation_id)
    current = found.current
    _require(found.key == key and current.project.id == key.project_id, "project_mismatch")
    _require(
        found.actor == supplied and _current_actor(found.actor, current.project), "unauthorized"
    )
    _require(len(current.reviewers) <= MAX_REVIEWERS, "reviewer_bound")
    generations = dict(found.account_generations)
    principals = {
        candidate.key.principal_id
        for candidate in (current.requester, *current.reviewers, found.actor)
    } | {current.project.user_id}
    _require(all(principals) and principals <= generations.keys(), "unverified_account")
    principal = supplied.key.principal_id
    assert principal is not None
    _require(generations[principal] == actor.account_generation, "stale_account")
    _require(level_satisfies(found.actor.caller.level, LEVEL_EDIT), "unauthorized")
    _require(current.limits.owner_id == current.project.user_id, "stale_owner")
    _require(current.accountable_role.project_id == key.project_id, "project_mismatch")
    target = found.destination
    _require(
        target is not None
        and target.launch == current.provider.launch
        and bool(target.launch.launch_id and target.launch.generation)
        and target.capability == current.provider.capability
        and target.host_launch.session_id == current.accountable_role.active_session_id
        and bool(
            target.host_launch.host_id
            and target.host_launch.session_id
            and target.host_launch.runner_id
        ),
        "unverified_destination",
    )
    if found.record:
        _require(found.record.key == key, "project_mismatch")
        _require(current.latest == found.record.latest, "stale_lookup")
        _require(found.record.destination == target, "lineage_mismatch")
    else:
        _require(current.latest is None, "stale_lookup")
    assert target is not None
    capability, destination = target.capability, target.destination
    _require(
        isinstance(destination, HttpNetworkDestination)
        and bool(capability.rules)
        and all(
            rule.host_pattern == destination.host and rule.port == destination.port
            for rule in capability.rules
        )
        if isinstance(capability, HttpCapability)
        else capability.route == destination,
        "destination_mismatch",
    )
    return found


def _receipt(found: GrantLookup, command: GrantCommand) -> GrantReceipt | None:
    if found.receipt is not None:
        _require(found.receipt.command == command, "conflicting_operation_id")
    return found.receipt


def _policy_context(found: GrantLookup) -> TrustedGrantContext:
    """Project-owned version accounting; this never invents enforcement evidence."""
    version = found.record.last_acknowledged_version if found.record else 0
    return replace(found.current, provider=replace(found.current.provider, version=version))


def _binding_matches(binding: TrustedHostBinding, intent: NetworkIntent) -> bool:
    change = binding.change
    return (
        binding.intent == intent
        and change.launch == intent.destination.host_launch
        and change.destination == intent.destination.destination
        and change.expected_version == intent.expected_version
        and (change.expires_at is None) == (intent.expires_at is None)
    )


def _recovery_intent(proof: TrustedRevokeEvidence | _VerifiedRevokeEvidence) -> NetworkIntent:
    return proof.approval.intent if isinstance(proof, TrustedRevokeEvidence) else proof.approval


def _select_recovery_approval(
    record: GrantRecord,
    *,
    original: NetworkIntent | None = None,
    provider_version: int | None = None,
) -> NetworkIntent:
    """Select only the retained or pending approval identified by exact proof.

    The authorized conditional version can select the single inspection target;
    the resulting evidence must still prove that complete original command.
    """
    _require(original is not None or type(provider_version) is int, "unverified_provider_version")
    candidates: list[NetworkIntent] = []
    for intent in (record.last_acknowledged_intent, record.approval_intent):
        if intent is None:
            continue
        if original is not None and intent != original:
            continue
        if provider_version is not None and intent.expected_version + 1 != provider_version:
            continue
        if intent not in candidates:
            candidates.append(intent)
    _require(len(candidates) == 1, "unrelated_recovery")
    selected = candidates[0]
    approval = (
        record.last_acknowledged_approval
        if selected == record.last_acknowledged_intent
        else record.latest
    )
    _require(approval is not None, "unverified_recovery")
    assert approval is not None
    _require(selected.request_id == approval.request.request_id, "unrelated_recovery")
    return selected


def _local_window(
    binding: TrustedHostBinding,
    project_clock_bound_us: int | None,
) -> tuple[int | None, int | None]:
    if (
        binding.bound_expires_at is None
        or _clock_tolerance(binding.host_clock_bound_us, project_clock_bound_us) is None
    ):
        return None, None
    assert binding.host_clock_bound_us is not None and project_clock_bound_us is not None
    try:
        center = _utc_us(binding.bound_expires_at)
    except ValueError:
        return None, None
    uncertainty = binding.host_clock_bound_us + project_clock_bound_us
    return center - uncertainty, center + uncertainty


def _expiry_comparison(
    found: GrantLookup,
    reply: TrustedGrantConfirmation,
) -> ExpiryComparison:
    if reply.intent.expires_at is None:
        refusal = _clock_refusal(reply.host_clock_bound_us, found.project_clock_bound_us)
        refusal = refusal or (
            "unverified_expiry"
            if reply.earliest_expiry_us is not None or reply.latest_expiry_us is not None
            else None
        )
        return ExpiryComparison(None, refusal)
    return compare_grant_expiry(
        reply.intent.expires_at,
        reply.earliest_expiry_us,
        reply.latest_expiry_us,
        found.current.now,
        host_clock_bound_us=reply.host_clock_bound_us,
        project_clock_bound_us=found.project_clock_bound_us,
    )


def _local_confirmation(
    found: GrantLookup,
    binding: TrustedHostBinding | None,
    observation: NetworkGrantObservation | None,
) -> TrustedGrantConfirmation | None:
    record = found.record
    if (
        record is None
        or record.intent is None
        or binding is None
        or not _binding_matches(binding, record.intent)
        or not change_confirmed(binding.change, observation)
    ):
        return None
    assert observation is not None
    earliest, latest = _local_window(binding, found.project_clock_bound_us)
    return TrustedGrantConfirmation(
        record.intent,
        observation.grant.version,
        "removed" if record.intent.expires_at is None else "enforced",
        earliest,
        latest,
        binding.host_clock_bound_us,
        observation.remaining_access == "independent",
    )


class GrantOperations:
    def __init__(self, store: GrantStore) -> None:
        self._store = store

    def execute(
        self,
        actor: AuthenticatedGrantActor,
        command: GrantCommand,
        *,
        recovery: TrustedRevokeEvidence | None = None,
    ) -> GrantReceipt:
        """Request, approve, deny or revoke; acknowledgements require host evidence."""
        _require(
            recovery is None or isinstance(recovery, TrustedRevokeEvidence), "unverified_recovery"
        )
        return self._execute(actor, command, recovery=recovery)

    def _execute(
        self,
        actor: AuthenticatedGrantActor,
        command: GrantCommand,
        *,
        recovery: TrustedRevokeEvidence | _VerifiedRevokeEvidence | None = None,
    ) -> GrantReceipt:
        """Portable recovery evidence is supplied only by the authenticated verifier."""
        _require(
            command.action in ("request", "approve", "deny", "revoke", "recover_revoke"),
            "invalid_action",
        )
        _require(
            command.confirmed_intent is None and command.confirmed_reply is None,
            "unverified_confirmation",
        )
        found = _lookup(self._store, actor, command.key, command.operation_id)
        _require(command.actor == actor.actor.key, "actor_mismatch")
        retry = _receipt(found, command)
        if retry:
            return retry
        record = self._transition(found, command, recovery)
        return self._commit(actor, found, command, record)

    def _commit(
        self,
        actor: AuthenticatedGrantActor,
        found: GrantLookup,
        command: GrantCommand,
        record: GrantRecord,
        *,
        confirmation: Literal["pending", "confirmed"] = "pending",
        refusal: str | None = None,
        may_have_applied: bool = False,
    ) -> GrantReceipt:
        receipt = GrantReceipt(
            command,
            record.revision,
            record.status,
            confirmation,
            record.actual_expires_at,
            refusal,
            may_have_applied,
        )
        audit = GrantAudit(
            command.key,
            command.operation_id,
            command.actor,
            command.action,
            record.revision,
            found.current.now,
        )
        if self._store.commit(found, record, receipt, audit):
            return receipt
        # Recovery has one lookup/CAS budget; a loser needs another explicit attempt.
        _require(command.action not in ("recover_revoke", "ack"), "conditional_conflict")
        # A loser reads only the keyed receipt in a fresh authority-checked attempt.
        fresh = _lookup(self._store, actor, command.key, command.operation_id)
        retry = _receipt(fresh, command)
        _require(retry is not None, "conditional_conflict")
        assert retry is not None
        return retry

    def _transition(
        self,
        found: GrantLookup,
        command: GrantCommand,
        recovery: TrustedRevokeEvidence | _VerifiedRevokeEvidence | None = None,
    ) -> GrantRecord:
        current, prior = _policy_context(found), found.record
        _require(command.expected_revision == (prior.revision if prior else 0), "stale_revision")
        if command.action != "recover_revoke":
            _require(
                recovery is None
                and command.expected_pending_operation is None
                and command.expected_provider_version is None,
                "unexpected_recovery",
            )
        if command.action == "request":
            request = command.request
            _require(request is not None, "missing_request")
            assert request is not None
            _require(
                (request.project_id, request.grant_id)
                == (command.key.project_id, command.key.grant_id)
                and bool(request.request_id)
                and request.requester == command.actor,
                "request_mismatch",
            )
            if prior:
                _require(
                    prior.status == "approved" and prior.pending_operation is None,
                    "terminal_or_pending",
                )
                _require(current.now < prior.request.expires_at, "expired_lineage")
                _require(request.request_id not in prior.request_ids, "used_request_id")
            ids = prior.request_ids if prior else frozenset()
            _require(len(ids) < MAX_REQUEST_IDS, "request_history_full")
            approval = decide_grant(request, current)
            if isinstance(approval, GrantRefusal):
                raise GrantOperationError(approval.reason)
            if prior:
                _require(
                    request.requester == prior.request.requester
                    and request.launch == prior.request.launch
                    and request.capability == prior.request.capability,
                    "lineage_mismatch",
                )
            assert found.destination is not None
            return GrantRecord(
                command.key,
                command.expected_revision + 1,
                "requested",
                request,
                found.destination,
                prior.first_requested_at if prior else request.requested_at,
                ids | {request.request_id},
                prior.latest if prior else None,
                approval_intent=prior.approval_intent if prior else None,
                last_acknowledged_version=prior.last_acknowledged_version if prior else 0,
                actual_expires_at=prior.actual_expires_at if prior else None,
                last_acknowledged_approval=prior.last_acknowledged_approval if prior else None,
                last_acknowledged_intent=prior.last_acknowledged_intent if prior else None,
            )
        _require(prior is not None, "missing_grant")
        assert prior is not None
        _require(command.request is None, "unexpected_request")
        _require(
            prior.status not in ("denied", "revoked")
            and (prior.status != "revoking" or command.action == "recover_revoke"),
            "terminal_grant",
        )
        _require(
            found.destination == (prior.intent.destination if prior.intent else found.destination)
            and prior.request.launch == current.provider.launch
            and prior.request.capability == current.provider.capability,
            "lineage_mismatch",
        )
        if command.action in ("revoke", "recover_revoke"):
            owner = (
                is_project_owner(current.project, command.actor.principal_id)
                and command.actor.session_id is None
            )
            _require(owner or command.actor == prior.request.requester, "cannot_revoke")
            if command.action == "recover_revoke":
                self._require_recovery(found, command, recovery)
            status: GrantStatus = "revoking"
            latest = prior.latest
        else:
            _require(prior.status == "requested", "already_decided")
            role = found.actor.role
            _require(role is not None, "independent_role_required")
            assert role is not None
            approval = decide_grant(prior.request, current, reviewer_role_id=role.id)
            if isinstance(approval, GrantRefusal):
                raise GrantOperationError(approval.reason)
            _require(approval.issuer == command.actor, "actor_mismatch")
            if command.action == "deny" and prior.latest is not None:
                # Declining an extension does not remove the earlier approval.
                return replace(
                    prior,
                    revision=prior.revision + 1,
                    status="approved",
                    request=prior.latest.request,
                    latest=replace(prior.latest, request_ids=prior.request_ids),
                    intent=prior.approval_intent,
                    pending_operation=None,
                )
            status = "approved" if command.action == "approve" else "denied"
            latest = (
                replace(
                    approval,
                    first_requested_at=prior.first_requested_at,
                    request_ids=prior.request_ids,
                )
                if status == "approved"
                else prior.latest
            )
        intent = None
        if status in ("approved", "revoking"):
            assert found.destination is not None
            withdrawal = (
                _recovery_intent(recovery)
                if command.action == "recover_revoke" and recovery
                else prior.last_acknowledged_intent or prior.approval_intent
            )
            intent = NetworkIntent(
                command.key,
                command.operation_id,
                withdrawal.request_id
                if status == "revoking" and withdrawal is not None
                else prior.request.request_id,
                found.destination,
                (
                    command.expected_provider_version
                    if command.action == "recover_revoke"
                    and command.expected_provider_version is not None
                    else current.provider.version
                ),
                prior.request.expires_at if status == "approved" else None,
                prior.last_acknowledged_version,
            )
        return replace(
            prior,
            revision=prior.revision + 1,
            status=status,
            latest=latest,
            intent=intent,
            pending_operation=command.operation_id if intent else None,
            approval_intent=intent if status == "approved" else prior.approval_intent,
            actual_expires_at=None if status == "approved" else prior.actual_expires_at,
            requires_withdrawal=False,
        )

    @staticmethod
    def _require_recovery(
        found: GrantLookup,
        command: GrantCommand,
        proof: TrustedRevokeEvidence | _VerifiedRevokeEvidence | None,
    ) -> None:
        record = found.record
        _require(
            record is not None
            and record.status == "revoking"
            and record.pending_operation is not None
            and record.intent is not None,
            "no_pending_withdrawal",
        )
        assert record is not None and record.intent is not None
        _require(proof is not None, "unverified_recovery")
        assert proof is not None
        if isinstance(proof, _VerifiedRevokeEvidence):
            _require(proof.expected_record == record, "stale_recovery")
            _require(proof.attempt_is_current(), "stale_attempt")
            _require(
                proof.project_clock_bound_us == found.project_clock_bound_us,
                "project_clock_bound_unavailable",
            )
        _require(
            proof.revision == record.revision
            and proof.pending_operation
            == command.expected_pending_operation
            == record.pending_operation
            == record.intent.operation_id,
            "stale_recovery",
        )
        original = _recovery_intent(proof)
        approval_intent = _select_recovery_approval(record, original=original)
        _require(
            approval_intent.key == command.key
            and approval_intent.destination == found.destination,
            "unrelated_recovery",
        )
        if isinstance(proof, TrustedRevokeEvidence):
            _require(_binding_matches(proof.approval, approval_intent), "unrelated_recovery")
            confirmed = change_confirmed(proof.approval.change, proof.observation)
            version = proof.observation.grant.version
        else:
            confirmed, version = True, proof.provider_version
        # Withdrawal needs a fresh conditional state proof, not a UTC clock mapping.
        _require(
            command.expected_provider_version == version
            and version == approval_intent.expected_version + 1
            and record.last_acknowledged_version <= version
            and record.intent.expected_version <= version
            and confirmed,
            "unverified_provider_version",
        )

    def inspect(
        self,
        actor: AuthenticatedGrantActor,
        key: GrantKey,
        binding: TrustedHostBinding | None = None,
        observation: NetworkGrantObservation | None = None,
        *,
        reply: TrustedGrantConfirmation | None = None,
    ) -> GrantInspection:
        """Fresh evidence only; stored receipts and approved status confer no access."""
        found = _lookup(self._store, actor, key, "inspect")
        record = found.record
        if record is None:
            return GrantInspection()
        _require(reply is None or (binding is None and observation is None), "ambiguous_reply")
        reply = reply or _local_confirmation(found, binding, observation)
        current = replace(
            _policy_context(found), revocation_requested=record.status in ("revoking", "revoked")
        )
        assessment = assess_access(current, None)
        if record.pending_operation is not None:
            return GrantInspection(
                authorized=assessment.authorized,
                revoke=assessment.revoke,
                confirmation="unknown"
                if (observation is not None or reply is not None) and reply is None
                else "pending",
                pending_operation=record.pending_operation,
                actual_expires_at=record.actual_expires_at,
                requires_withdrawal=record.requires_withdrawal,
            )
        actual = record.actual_expires_at
        valid = bool(
            reply
            and reply.intent == record.intent
            and reply.version == record.last_acknowledged_version
            and reply.version == reply.intent.expected_version + 1
        )
        compared = _expiry_comparison(found, reply) if valid and reply else ExpiryComparison(None)
        valid = valid and compared.refusal is None
        if actual is not None and compared.actual_expires_at is not None:
            actual = min(actual, compared.actual_expires_at)
        enforced = bool(
            valid
            and reply
            and reply.state == "enforced"
            and actual is not None
            and found.current.now < actual
        )
        removed = bool(valid and reply and reply.state == "removed" and record.status == "revoked")
        return GrantInspection(
            authorized=assessment.authorized,
            provider_enforced=enforced,
            effective=assessment.authorized and enforced,
            revocation_complete=removed,
            independently_authorized=bool(valid and reply and reply.independently_authorized),
            revoke=assessment.revoke,
            actual_expires_at=actual,
            requires_withdrawal=record.requires_withdrawal,
            confirmation="confirmed" if enforced or removed else "unknown",
        )

    def confirm(
        self,
        actor: AuthenticatedGrantActor,
        key: GrantKey,
        operation_id: str,
        ack_operation_id: str,
        reply: TrustedGrantConfirmation,
        *,
        expected_record: GrantRecord | None = None,
        attempt_is_current: Callable[[], bool] | None = None,
        expected_project_clock_bound_us: int | None = None,
    ) -> GrantReceipt:
        """One authority lookup and conditional receipt path for verified replies."""
        try:
            found = _lookup(self._store, actor, key, ack_operation_id)
            return self._confirm_found(
                actor,
                found,
                operation_id,
                ack_operation_id,
                reply,
                expected_record=expected_record,
                attempt_is_current=attempt_is_current,
                expected_project_clock_bound_us=expected_project_clock_bound_us,
            )
        except GrantOperationError as error:
            raise GrantOperationError(str(error), may_have_applied=True) from error

    def _confirm_found(
        self,
        actor: AuthenticatedGrantActor,
        found: GrantLookup,
        operation_id: str,
        ack_operation_id: str,
        reply: TrustedGrantConfirmation,
        *,
        expected_record: GrantRecord | None = None,
        attempt_is_current: Callable[[], bool] | None = None,
        expected_project_clock_bound_us: int | None = None,
    ) -> GrantReceipt:
        record = found.record
        _require(
            reply.intent.key == found.key and reply.intent.operation_id == operation_id,
            "unrelated_confirmation",
        )
        if record is not None and record.status == "approved":
            _require(assess_access(_policy_context(found), None).authorized, "authority_lost")
        if found.receipt is not None:
            saved = found.receipt.command
            _require(
                saved.action == "ack"
                and saved.actor == actor.actor.key
                and saved.confirmed_intent == reply.intent
                and saved.confirmed_reply == reply,
                "conflicting_operation_id",
            )
            return found.receipt
        if expected_record is not None:
            _require(
                expected_record.pending_operation == operation_id and record == expected_record,
                "conditional_conflict",
            )
        if attempt_is_current is not None:
            _require(attempt_is_current(), "stale_attempt")
        if expected_project_clock_bound_us is not None:
            _require(
                found.project_clock_bound_us == expected_project_clock_bound_us,
                "project_clock_bound_unavailable",
            )
        _require(
            record is not None
            and record.intent == reply.intent
            and record.pending_operation == operation_id,
            "stale_intent",
        )
        assert record is not None
        _require(
            found.pending_receipt is not None
            and found.pending_receipt.command.actor == actor.actor.key,
            "actor_mismatch",
        )
        _require(
            reply.intent.last_acknowledged_version == record.last_acknowledged_version
            and reply.version == reply.intent.expected_version + 1
            and reply.version > record.last_acknowledged_version,
            "stale_confirmation_version",
        )
        _require(not record.requires_withdrawal, "withdrawal_required")
        compared = _expiry_comparison(found, reply)
        expected_state = "removed" if reply.intent.expires_at is None else "enforced"
        refusal = compared.refusal or (
            "unconfirmed_provider_state" if reply.state != expected_state else None
        )
        accepted = refusal is None
        actual = compared.actual_expires_at or record.actual_expires_at
        if actual is not None and record.actual_expires_at is not None:
            actual = min(actual, record.actual_expires_at)
        command = GrantCommand(
            found.key,
            ack_operation_id,
            actor.actor.key,
            "ack",
            record.revision,
            confirmed_intent=reply.intent,
            confirmed_reply=reply,
        )
        acknowledged = replace(
            record,
            revision=record.revision + 1,
            pending_operation=None if accepted else record.pending_operation,
            status="revoked" if accepted and expected_state == "removed" else record.status,
            last_acknowledged_version=reply.version
            if accepted
            else record.last_acknowledged_version,
            actual_expires_at=actual,
            requires_withdrawal=not accepted,
            last_acknowledged_approval=record.latest
            if accepted and expected_state == "enforced"
            else record.last_acknowledged_approval,
            last_acknowledged_intent=reply.intent
            if accepted and expected_state == "enforced"
            else record.last_acknowledged_intent,
        )
        return self._commit(
            actor,
            found,
            command,
            acknowledged,
            confirmation="confirmed" if accepted else "pending",
            refusal=refusal,
            may_have_applied=True,
        )

    def _reserve_untimed_withdrawal(
        self,
        actor: AuthenticatedGrantActor,
        found: GrantLookup,
        ack_operation_id: str,
        refusal: str,
    ) -> GrantReceipt:
        record = found.record
        assert record is not None and record.intent is not None
        _require(
            record.status == "revoking" and not record.requires_withdrawal, "withdrawal_required"
        )
        _require(record.pending_operation == record.intent.operation_id, "stale_intent")
        command = GrantCommand(
            found.key,
            ack_operation_id,
            actor.actor.key,
            "ack",
            record.revision,
            confirmed_intent=record.intent,
        )
        return self._commit(
            actor,
            found,
            command,
            replace(record, revision=record.revision + 1, requires_withdrawal=True),
            refusal=refusal,
            may_have_applied=True,
        )

    def _pending(
        self,
        actor: AuthenticatedGrantActor,
        key: GrantKey,
        operation_id: str,
        ack_operation_id: str,
        *,
        retry: bool,
    ) -> GrantLookup | None:
        found = _lookup(self._store, actor, key, ack_operation_id)
        if found.receipt is not None:
            saved = found.receipt.command
            _require(
                saved.action == "ack"
                and saved.actor == actor.actor.key
                and saved.confirmed_intent is not None
                and saved.confirmed_intent.operation_id == operation_id,
                "conflicting_operation_id",
            )
            if found.record is not None and found.record.status == "approved":
                _require(assess_access(_policy_context(found), None).authorized, "authority_lost")
            return found
        record, receipt = found.record, found.pending_receipt
        _require(record is not None and receipt is not None, "uncommitted_intent")
        assert record is not None and receipt is not None
        if retry and record.pending_operation != operation_id:
            return None
        _require(receipt.command.actor == actor.actor.key, "actor_mismatch")
        _require(
            record.pending_operation == operation_id
            and record.intent is not None
            and record.intent.operation_id == operation_id,
            "stale_intent",
        )
        return found

    def apply_pending(
        self,
        actor: AuthenticatedGrantActor,
        key: GrantKey,
        operation_id: str,
        ack_operation_id: str,
        binding: TrustedHostBinding | None,
        transport: ApplySandboxNetworkChange,
        *,
        retry: bool = False,
    ) -> GrantReceipt | None:
        """Explicit post-commit call. Ambiguity leaves the committed intent pending."""
        found = self._pending(actor, key, operation_id, ack_operation_id, retry=retry)
        if found is None:
            return None
        if found.receipt is not None:
            _require(
                binding is not None and found.receipt.command.confirmed_intent == binding.intent,
                "conflicting_operation_id",
            )
            return found.receipt
        record = found.record
        assert record is not None
        _require(
            binding is not None
            and binding.intent == record.intent
            and binding.intent.destination == found.destination,
            "unverified_binding",
        )
        assert binding is not None
        assert record.intent is not None
        _require(
            _binding_matches(binding, record.intent),
            "unverified_binding",
        )
        _require(not record.requires_withdrawal, "withdrawal_required")
        if record.status == "revoking":
            clock_refusal = _clock_refusal(
                binding.host_clock_bound_us, found.project_clock_bound_us
            )
            if clock_refusal:
                pending = self._reserve_untimed_withdrawal(
                    actor, found, ack_operation_id, clock_refusal
                )
                if not retry:
                    with suppress(TimeoutError, ConnectionError, NotImplementedError):
                        transport.apply_sandbox_network_change(record.intent, binding)
                return pending
        if record.status == "approved":
            _require(assess_access(_policy_context(found), None).authorized, "authority_lost")
            earliest, latest = _local_window(binding, found.project_clock_bound_us)
            compared = (
                compare_grant_expiry(
                    record.intent.expires_at,
                    earliest,
                    latest,
                    found.current.now,
                    host_clock_bound_us=binding.host_clock_bound_us,
                    project_clock_bound_us=found.project_clock_bound_us,
                )
                if record.intent.expires_at is not None
                else ExpiryComparison(None, "unverified_expiry")
            )
            _require(compared.refusal is None, compared.refusal or "unverified_expiry")
        try:
            observation = (
                transport.inspect_sandbox_network_change(record.intent, binding)
                if retry
                else transport.apply_sandbox_network_change(record.intent, binding)
            )
        except (TimeoutError, ConnectionError, NotImplementedError):
            return None
        # Re-read authority after network I/O; never reuse a caller saved with the intent.
        try:
            fresh = _lookup(self._store, actor, key, ack_operation_id)
            reply = _local_confirmation(fresh, binding, observation)
            if reply is None:
                return None
            return self._confirm_found(
                actor, fresh, operation_id, ack_operation_id, reply, expected_record=record
            )
        except GrantOperationError as error:
            raise GrantOperationError(str(error), may_have_applied=True) from error
