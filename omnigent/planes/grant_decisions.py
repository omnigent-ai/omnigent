"""Inert project-plane decisions over trusted, current project/provider snapshots.

Callers must resolve authority and policy outside chat, and supply a fresh snapshot
for every decision. Nothing here authenticates, stores, dispatches or enforces a grant.
Provider adapters and authenticated operations must verify this contract first.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from omnigent.entities import Project
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ProjectIdentity
from omnigent.inner.datamodel import TcpEgressRoute
from omnigent.inner.egress.rules import EgressRule
from omnigent.server.auth import LEVEL_EDIT, level_satisfies


@dataclass(frozen=True)
class HttpCapability:
    rules: tuple[EgressRule, ...]


@dataclass(frozen=True)
class NamedTcpCapability:
    route: TcpEgressRoute


type Capability = HttpCapability | NamedTcpCapability


@dataclass(frozen=True)
class LaunchIdentity:
    launch_id: str
    generation: str


@dataclass(frozen=True)
class ActorKey:
    principal_id: str | None
    session_id: str | None
    role_id: str | None


@dataclass(frozen=True)
class GrantActor:
    caller: FactoryCaller
    role: ProjectIdentity | None = None

    @property
    def key(self) -> ActorKey:
        return ActorKey(
            self.caller.principal_id,
            self.caller.source_session_id,
            self.role.id if self.role else None,
        )


@dataclass(frozen=True)
class OwnerLimits:
    """Human-maintained policy; decisions cannot alter these limits."""

    owner_id: str
    revision: str
    http_rules: tuple[EgressRule, ...]
    tcp_routes: tuple[TcpEgressRoute, ...]
    max_duration: timedelta
    max_total_duration: timedelta
    max_request_age: timedelta


@dataclass(frozen=True)
class GrantRequest:
    project_id: str
    grant_id: str
    request_id: str
    requester: ActorKey
    accountable_role_id: str
    accountable_session_id: str
    launch: LaunchIdentity
    expected_version: int
    limits_revision: str
    capability: Capability
    requested_at: datetime
    expires_at: datetime
    previous_request_id: str | None = None


@dataclass(frozen=True)
class GrantApproval:
    """A conditional intent, never evidence that access is effective."""

    request: GrantRequest
    issuer: ActorKey
    first_requested_at: datetime
    request_ids: frozenset[str]


@dataclass(frozen=True)
class GrantRefusal:
    reason: str
    requires_human: bool = False


@dataclass(frozen=True)
class ProviderSnapshot:
    launch: LaunchIdentity
    capability: Capability
    version: int
    http_supported: bool
    tcp_names: frozenset[str]


@dataclass(frozen=True)
class TrustedGrantContext:
    """Current project-plane authority and provider state for one access lineage.

    Callers resolve current membership and role authority into ``FactoryCaller``.
    ``latest`` includes pending approvals for this subject/capability, so a renewal
    cannot consume an old predecessor. Independent access is outside this lineage.
    """

    project: Project
    requester: GrantActor
    accountable_role: ProjectIdentity
    reviewers: tuple[GrantActor, ...]
    limits: OwnerLimits
    provider: ProviderSnapshot
    now: datetime
    eligible_reviewer_ids: frozenset[str] = frozenset({LEAD_IDENTITY_UUID})
    conflicted_role_ids: frozenset[str] = frozenset()
    latest: GrantApproval | None = None
    revocation_requested: bool = False


def _current_actor(actor: GrantActor, project: Project) -> bool:
    caller, role = actor.caller, actor.role
    if (
        caller.project.id != project.id
        or caller.project.user_id != project.user_id
        or not caller.principal_id
        or not level_satisfies(caller.level, LEVEL_EDIT)
        or caller.level_cap is not None
    ):
        return False
    if caller.source_session_id is None:
        return role is None
    return bool(
        role
        and role.project_id == project.id
        and role.active_session_id == caller.source_session_id
    )


def _eligible_reviewer(actor: GrantActor, current: TrustedGrantContext) -> bool:
    role, requester = actor.role, current.requester.key
    return bool(
        _current_actor(actor, current.project)
        and role
        and role.id in current.eligible_reviewer_ids
        and role.id not in current.conflicted_role_ids
        and role.id not in (requester.role_id, current.accountable_role.id)
        and actor.key.session_id != requester.session_id
        # Independent roles can share credentials; a person cannot approve their own ask.
        and (requester.session_id is not None or actor.key.principal_id != requester.principal_id)
    )


def _authority_error(request: GrantRequest, current: TrustedGrantContext) -> str | None:
    role, limits = current.accountable_role, current.limits
    if request.project_id != current.project.id or request.launch != current.provider.launch:
        return "stale_project_or_launch"
    if (
        request.requester != current.requester.key
        or not _current_actor(current.requester, current.project)
        or role.project_id != current.project.id
        or role.id != request.accountable_role_id
        or role.active_session_id != request.accountable_session_id
    ):
        return "authority_lost"
    if limits.owner_id != current.project.user_id or request.limits_revision != limits.revision:
        return "stale_owner_limits"
    capability = request.capability
    if isinstance(capability, HttpCapability):
        if not current.provider.http_supported:
            return "unsupported_capability"
        allowed = bool(capability.rules) and all(
            rule in limits.http_rules for rule in capability.rules
        )
    else:
        if capability.route.name not in current.provider.tcp_names:
            return "unsupported_capability"
        allowed = capability.route in limits.tcp_routes
    # Only exact parsed policy members are accepted; glob containment is not inferred.
    if not allowed:
        return "outside_owner_limits"
    if capability != current.provider.capability:
        return "stale_capability"
    return None


def decide_grant(
    request: GrantRequest,
    current: TrustedGrantContext,
    *,
    reviewer_role_id: str | None = None,
) -> GrantApproval | GrantRefusal:
    """Decide once from trusted inputs; retries keep the original deadline and version."""
    error = _authority_error(request, current)
    if error:
        return GrantRefusal(error, requires_human=error == "outside_owner_limits")
    limits, latest = current.limits, current.latest
    if current.revocation_requested:
        return GrantRefusal("revoked_grant")
    if (
        request.requested_at > current.now
        or current.now - request.requested_at >= limits.max_request_age
        or request.expires_at <= current.now
    ):
        return GrantRefusal("stale_request")
    if request.expected_version != current.provider.version:
        return GrantRefusal("stale_version")
    first_requested_at = latest.first_requested_at if latest else request.requested_at
    if (
        limits.max_duration <= timedelta(0)
        or limits.max_total_duration <= timedelta(0)
        or request.expires_at - request.requested_at > limits.max_duration
        or request.expires_at - first_requested_at > limits.max_total_duration
    ):
        return GrantRefusal("outside_owner_limits", requires_human=True)
    reviewers = [actor for actor in current.reviewers if _eligible_reviewer(actor, current)]
    if latest and request == latest.request:
        if reviewer_role_id is not None and reviewer_role_id != latest.issuer.role_id:
            return GrantRefusal("retry_mismatch")
        return (
            latest
            if any(actor.key == latest.issuer for actor in reviewers)
            else GrantRefusal("issuer_lost")
        )
    if latest:
        previous = latest.request
        if (
            request.grant_id != previous.grant_id
            or request.request_id in latest.request_ids
            or request.previous_request_id != previous.request_id
            or request.requester != previous.requester
            or request.accountable_role_id != previous.accountable_role_id
            or request.accountable_session_id != previous.accountable_session_id
            or request.launch != previous.launch
            or request.capability != previous.capability
            or current.now >= previous.expires_at
            or request.expires_at <= previous.expires_at
            or not any(actor.key == latest.issuer for actor in reviewers)
        ):
            return GrantRefusal("invalid_renewal")
    elif request.previous_request_id is not None:
        return GrantRefusal("missing_predecessor")
    if reviewer_role_id is not None:
        reviewers = [actor for actor in reviewers if actor.key.role_id == reviewer_role_id]
    # Prefer the reserved Lead, then a deterministic eligible independent role.
    reviewers.sort(
        key=lambda actor: (not actor.role.is_lead, actor.role.id) if actor.role else (True, "")
    )
    if not reviewers:
        return GrantRefusal("no_independent_reviewer", requires_human=True)
    request_ids = (latest.request_ids if latest else frozenset()) | {request.request_id}
    return GrantApproval(request, reviewers[0].key, first_requested_at, request_ids)


@dataclass(frozen=True)
class EnforcementEvidence:
    """A fresh provider observation, never a command acknowledgement or sent request."""

    project_id: str
    grant_id: str
    request_id: str
    launch: LaunchIdentity
    capability: Capability
    version: int
    state: Literal["unknown", "enforced", "removed"]
    expires_at: datetime | None = None
    independently_authorized: bool = False


@dataclass(frozen=True)
class RevokeIntent:
    """Remove only this lineage's contribution; preserve all independent policy."""

    project_id: str
    grant_id: str
    launch: LaunchIdentity
    capability: Capability
    expected_version: int


@dataclass(frozen=True)
class AccessAssessment:
    authorized: bool = False
    provider_enforced: bool = False
    effective: bool = False
    revocation_complete: bool = False
    independently_authorized: bool = False
    revoke: RevokeIntent | None = None


def assess_access(
    current: TrustedGrantContext, evidence: EnforcementEvidence | None
) -> AccessAssessment:
    """Assess the latest approval, including issuer loss, without changing provider state."""
    approval = current.latest
    if approval is None:
        return AccessAssessment()
    request = approval.request
    valid = (
        _authority_error(request, current) is None
        and not current.revocation_requested
        and request.requested_at <= current.now
        and current.now < request.expires_at
        and request.expires_at - request.requested_at <= current.limits.max_duration
        and request.expires_at - approval.first_requested_at <= current.limits.max_total_duration
        and any(
            actor.key == approval.issuer and _eligible_reviewer(actor, current)
            for actor in current.reviewers
        )
    )
    confirmed = bool(
        evidence
        and evidence.project_id == request.project_id
        and evidence.grant_id == request.grant_id
        and evidence.request_id == request.request_id
        and evidence.launch == request.launch == current.provider.launch
        and evidence.capability == request.capability == current.provider.capability
        and evidence.version == current.provider.version
        and evidence.version > request.expected_version
    )
    removed = bool(confirmed and evidence and evidence.state == "removed")
    enforced = bool(
        confirmed
        and evidence
        and evidence.state == "enforced"
        and evidence.expires_at == request.expires_at
        and current.now < request.expires_at
    )
    revoke = None
    if (
        not valid
        and not removed
        and request.launch == current.provider.launch
        and request.capability == current.provider.capability
    ):
        revoke = RevokeIntent(
            request.project_id,
            request.grant_id,
            request.launch,
            request.capability,
            current.provider.version,
        )
    return AccessAssessment(
        authorized=valid,
        provider_enforced=enforced,
        effective=valid and enforced,
        revocation_complete=removed,
        independently_authorized=bool(
            confirmed
            and evidence
            and evidence.state != "unknown"
            and evidence.independently_authorized
        ),
        revoke=revoke,
    )
