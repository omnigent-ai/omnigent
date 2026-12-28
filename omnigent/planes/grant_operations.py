"""Inert project-owned grant operations; no store, auth, RPC or runtime wiring.

Only an authenticated boundary may construct actors and trusted lookup inputs.
The store must commit authority predicates, the grant CAS and its receipt/audit
atomically. Host delivery is a separate, explicitly invoked service contract.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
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
    EnforcementEvidence,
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
type GrantStatus = Literal["requested", "approved", "denied", "revoking", "revoked"]
type GrantAction = Literal["request", "approve", "deny", "revoke", "recover_revoke", "ack"]


class GrantOperationError(ValueError):
    """A fixed, non-secret refusal code."""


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


@dataclass(frozen=True)
class TrustedHostBinding:
    """Trusted exact binding; supplies, never derives, host generation and deadline.

    A future launch owner must verify both clocks and generation identities.
    This value is local and transient; it is never a durable or wire encoding.
    """

    intent: NetworkIntent
    change: NetworkGrantChange
    # Launch-owner attestation of the actual host deadline in project time.
    bound_expires_at: datetime | None = None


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
class GrantInspection(AccessAssessment):
    confirmation: Literal["pending", "unknown", "confirmed"] = "unknown"
    pending_operation: str | None = None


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


@dataclass(frozen=True)
class GrantReceipt:
    command: GrantCommand
    revision: int
    status: GrantStatus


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


class GrantStore(Protocol):
    """No implementation until the separately approved additive storage rollout."""

    def lookup(self, key: GrantKey, actor: ActorKey, operation_id: str) -> GrantLookup:
        """One fixed-key lookup; at most six eligible reviewers, no member listing.

        Resolve owner/policy, role bindings, principal shares/account generations,
        destination, latest request and keyed receipt. Missing proof fails closed.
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


def _binding_matches(
    binding: TrustedHostBinding, intent: NetworkIntent, *, exact_deadline: bool = True
) -> bool:
    change = binding.change
    return (
        binding.intent == intent
        and change.launch == intent.destination.host_launch
        and change.destination == intent.destination.destination
        and change.expected_version == intent.expected_version
        and (change.expires_at is None) == (intent.expires_at is None)
        and (binding.bound_expires_at is None) == (intent.expires_at is None)
        and (not exact_deadline or binding.bound_expires_at == intent.expires_at)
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
            command.action in ("request", "approve", "deny", "revoke", "recover_revoke"),
            "invalid_action",
        )
        _require(command.confirmed_intent is None, "unverified_confirmation")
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
    ) -> GrantReceipt:
        receipt = GrantReceipt(command, record.revision, record.status)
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
        _require(command.action != "recover_revoke", "conditional_conflict")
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
        recovery: TrustedRevokeEvidence | None = None,
    ) -> GrantRecord:
        current, prior = found.current, found.record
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
            intent = NetworkIntent(
                command.key,
                command.operation_id,
                prior.request.request_id,
                found.destination,
                (
                    command.expected_provider_version
                    if command.action == "recover_revoke"
                    and command.expected_provider_version is not None
                    else current.provider.version
                ),
                prior.request.expires_at if status == "approved" else None,
            )
        return replace(
            prior,
            revision=prior.revision + 1,
            status=status,
            latest=latest,
            intent=intent,
            pending_operation=command.operation_id if intent else None,
            approval_intent=intent if status == "approved" else prior.approval_intent,
        )

    @staticmethod
    def _require_recovery(
        found: GrantLookup, command: GrantCommand, proof: TrustedRevokeEvidence | None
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
        approval = record.approval_intent
        _require(proof is not None and approval is not None, "unverified_recovery")
        assert proof is not None and approval is not None
        _require(
            proof.revision == record.revision
            and proof.pending_operation
            == command.expected_pending_operation
            == record.pending_operation
            == record.intent.operation_id,
            "stale_recovery",
        )
        _require(
            approval.key == command.key
            and approval.destination == found.destination
            and record.latest is not None
            and approval.request_id == record.latest.request.request_id
            and _binding_matches(proof.approval, approval, exact_deadline=False),
            "unrelated_recovery",
        )
        deadline = proof.approval.bound_expires_at
        _require(
            deadline is not None
            and approval.expires_at is not None
            and found.current.now < deadline <= approval.expires_at,
            "unverified_deadline",
        )
        _require(
            command.expected_provider_version == proof.observation.grant.version
            and found.current.provider.version <= proof.observation.grant.version
            and record.intent.expected_version <= proof.observation.grant.version
            and change_confirmed(proof.approval.change, proof.observation),
            "unverified_provider_version",
        )

    def inspect(
        self,
        actor: AuthenticatedGrantActor,
        key: GrantKey,
        binding: TrustedHostBinding | None = None,
        observation: NetworkGrantObservation | None = None,
    ) -> GrantInspection:
        """Fresh evidence only; stored receipts and approved status confer no access."""
        found = _lookup(self._store, actor, key, "inspect")
        record = found.record
        if record is None:
            return GrantInspection()
        evidence = self._evidence(found, binding, observation) if binding else None
        current = replace(
            found.current, revocation_requested=record.status in ("revoking", "revoked")
        )
        assessment = assess_access(current, evidence)
        if record.pending_operation is not None:
            return GrantInspection(
                authorized=assessment.authorized,
                revoke=assessment.revoke,
                confirmation="unknown"
                if observation is not None and evidence is None
                else "pending",
                pending_operation=record.pending_operation,
            )
        if record.status in ("revoking", "revoked") and evidence and evidence.state == "removed":
            assessment = replace(
                assessment,
                revocation_complete=True,
                independently_authorized=evidence.independently_authorized,
            )
        return GrantInspection(
            **vars(assessment),
            confirmation=(
                "confirmed"
                if assessment.effective or assessment.revocation_complete
                else "unknown"
            ),
        )

    @staticmethod
    def _evidence(
        found: GrantLookup,
        binding: TrustedHostBinding | None,
        observation: NetworkGrantObservation | None,
    ) -> EnforcementEvidence | None:
        record = found.record
        if record is None or record.intent is None or binding is None:
            return None
        intent, change = record.intent, binding.change
        if not (
            _binding_matches(binding, intent)
            and found.destination == intent.destination
            and change_confirmed(change, observation)
            and observation is not None
            and observation.grant.version == found.current.provider.version
            and (intent.expires_at is None or found.current.now < intent.expires_at)
        ):
            return None
        assert observation is not None
        return EnforcementEvidence(
            found.key.project_id,
            found.key.grant_id,
            intent.request_id,
            intent.destination.launch,
            intent.destination.capability,
            observation.grant.version,
            "removed" if intent.expires_at is None else "enforced",
            intent.expires_at,
            observation.remaining_access == "independent",
        )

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
        found = _lookup(self._store, actor, key, ack_operation_id)
        if found.receipt is not None:
            saved = found.receipt.command
            _require(
                binding is not None
                and saved.action == "ack"
                and saved.actor == actor.actor.key
                and saved.confirmed_intent == binding.intent
                and binding.intent.operation_id == operation_id,
                "conflicting_operation_id",
            )
            return found.receipt
        record, receipt = found.record, found.pending_receipt
        _require(record is not None and receipt is not None, "uncommitted_intent")
        assert record is not None and receipt is not None
        if retry and record.pending_operation != operation_id:
            return None
        _require(receipt.command.actor == actor.actor.key, "actor_mismatch")
        _require(
            record.pending_operation == operation_id and record.intent is not None, "stale_intent"
        )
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
        if record.status == "approved":
            _require(assess_access(found.current, None).authorized, "authority_lost")
        try:
            observation = (
                transport.inspect_sandbox_network_change(record.intent, binding)
                if retry
                else transport.apply_sandbox_network_change(record.intent, binding)
            )
        except (TimeoutError, ConnectionError, NotImplementedError):
            return None
        # Re-read authority after network I/O; never reuse a caller saved with the intent.
        fresh = _lookup(self._store, actor, key, ack_operation_id)
        if record.status == "approved":
            _require(assess_access(fresh.current, None).authorized, "authority_lost")
        evidence = self._evidence(fresh, binding, observation)
        if evidence is None:
            return None
        _require(fresh.record == record, "conditional_conflict")
        command = GrantCommand(
            key,
            ack_operation_id,
            actor.actor.key,
            "ack",
            record.revision,
            confirmed_intent=record.intent,
        )
        acknowledged = replace(
            record,
            revision=record.revision + 1,
            pending_operation=None,
            status="revoked" if record.status == "revoking" else record.status,
        )
        return self._commit(actor, fresh, command, acknowledged)
