"""Bounded approval definitions and the shared, I/O-free requirement evaluator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.ticket_kinds import is_kind_id, normalize_kind
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE

APPROVAL_DEFINITIONS_MAX = 16
APPROVAL_STATE_MAX_BYTES = 8_000
APPROVAL_TARGETS_MAX = 8
APPROVAL_GRANTS_MAX = 32
APPROVAL_SIGNER_LINEAGE_MAX_JSON_BYTES = 128


class PolicyValue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ApprovalAuthority(PolicyValue):
    owner_included: bool
    member_ids: list[str] = Field(max_length=20)
    project_roles: list[Literal["editor", "manager"]] = Field(max_length=2)
    actor_kind: Literal["human"] = "human"

    @model_validator(mode="after")
    def _distinct(self) -> ApprovalAuthority:
        if len(set(self.member_ids)) != len(self.member_ids) or len(
            set(self.project_roles)
        ) != len(self.project_roles):
            raise ValueError("approvers must not repeat")
        if any(not member.strip() or len(member) > 128 for member in self.member_ids):
            raise ValueError("each member ID must be 1-128 characters")
        return self


class ApprovalDefinition(PolicyValue):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    scope: Literal["ticket", "deliverable_revision"]
    authority: ApprovalAuthority

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not is_kind_id(value):
            raise ValueError("use a stable lowercase ID matching [a-z][a-z0-9_-]{0,63}")
        return value

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be blank")
        return value


class ApprovalCondition(PolicyValue):
    kinds: list[str] = Field(default_factory=list, max_length=32)
    risk: Literal["any", "present", "absent"] = "any"
    requesters: list[Literal["project_owner", "member", "external", "unknown"]] = Field(
        default_factory=list, max_length=4
    )

    @model_validator(mode="after")
    def _distinct(self) -> ApprovalCondition:
        if len(set(self.kinds)) != len(self.kinds) or len(set(self.requesters)) != len(
            self.requesters
        ):
            raise ValueError("conditions must not repeat")
        return self


class ApprovalRequirement(PolicyValue):
    id: str = Field(min_length=1, max_length=64)
    approval_id: str = Field(min_length=1, max_length=64)
    when: ApprovalCondition = Field(default_factory=ApprovalCondition)


@dataclass(frozen=True)
class SignerFacts:
    principal_id: str | None
    is_human: bool
    level: int | None
    available: bool
    identity_lineage: str | None = None
    unavailable_reason: str | None = None
    # Transaction-local access evidence, independent of account-registration availability.
    membership_checked: bool = False
    lead_exists: bool | None = None


@dataclass(frozen=True)
class AuthorityDecision:
    eligible: bool
    reason: str | None = None


def approval_authority(
    authority: ApprovalAuthority, signer: SignerFacts, owner_id: str | None
) -> AuthorityDecision:
    """Check explicit human selectors; unknown access never grants authority."""
    if not signer.available or not signer.principal_id or not signer.identity_lineage:
        return AuthorityDecision(
            False, signer.unavailable_reason or "Current signer identity or access is unavailable"
        )
    if not signer.is_human:
        return AuthorityDecision(False, "Only a person can give this approval")
    if signer.level not in (LEVEL_EDIT, LEVEL_MANAGE):
        return AuthorityDecision(False, "Current project Edit access or higher is required")
    if signer.principal_id == owner_id:
        selected = authority.owner_included
    else:
        role = "manager" if signer.level == LEVEL_MANAGE else "editor"
        selected = signer.principal_id in authority.member_ids or role in authority.project_roles
    return AuthorityDecision(
        selected, None if selected else "This person is not a configured approver"
    )


@dataclass(frozen=True)
class TicketApprovalFacts:
    project_owner: str | None
    requested_by: str | None
    kind: str | None
    risk: str | None
    context_generation: int
    lineage: str


@dataclass(frozen=True)
class DeliverableRevision:
    id: str
    name: str
    revision: str
    generation: int
    available: bool = True


@dataclass(frozen=True)
class ApprovalGrant:
    id: str
    approval_id: str
    signer_id: str
    signer_lineage: str
    given_at: int
    policy_revision: int
    authority_generation: int
    context_generation: int
    lineage: str
    target_id: str | None = None
    target_revision: str | None = None
    target_generation: int | None = None
    revoked: bool = False
    policy_lineage: str = ""
    source_session_id: str | None = None


def evaluate_approvals(
    definitions: list[ApprovalDefinition],
    requirements: list[ApprovalRequirement],
    *,
    policy_revision: int,
    authority_generation: int,
    ticket: TicketApprovalFacts,
    targets: tuple[DeliverableRevision, ...] = (),
    grants: tuple[ApprovalGrant, ...] = (),
    signers: Mapping[str, SignerFacts],
    caller: SignerFacts,
    available: bool = True,
    policy_lineage: str,
    configured_kinds: frozenset[str],
) -> dict[str, Any]:
    """Resolve visible requirements from bounded facts supplied by trusted adapters."""
    if (
        len(definitions) > APPROVAL_DEFINITIONS_MAX
        or len(requirements) > 32
        or len(targets) > APPROVAL_TARGETS_MAX
        or len(grants) > APPROVAL_GRANTS_MAX
    ):
        raise ValueError("Approval evaluation exceeds configured bounds")
    available = (
        available
        and bool(policy_lineage)
        and bool(configured_kinds)
        and policy_revision > 0
        and authority_generation > 0
    )
    requester = (
        "unknown"
        if not ticket.requested_by or not ticket.project_owner
        else "external"
        if ticket.requested_by.startswith("github:")
        else "project_owner"
        if ticket.requested_by == ticket.project_owner
        else "member"
    )
    kind_id = normalize_kind(ticket.kind or "")
    kind_known = bool(kind_id) and (kind_id in configured_kinds)
    matched: dict[str, list[str]] = {}
    explanations: dict[str, list[str]] = {}
    unknown: set[str] = set()
    for row in requirements:
        condition = row.when
        uncertain = False
        if condition.kinds and kind_id not in condition.kinds:
            if not kind_known:
                uncertain = True
            else:
                continue
        if condition.risk != "any" and (ticket.risk is not None) != (condition.risk == "present"):
            continue
        if condition.requesters and requester not in condition.requesters:
            if requester == "unknown":
                uncertain = True
            else:
                continue
        if uncertain:
            unknown.add(row.approval_id)
        matched.setdefault(row.approval_id, []).append(row.id)
        reasons = []
        if condition.kinds:
            reasons.append("kind is " + " or ".join(condition.kinds))
        if condition.risk != "any":
            reasons.append("risk label is " + condition.risk)
        if condition.requesters:
            names = {
                "project_owner": "the project owner",
                "member": "another identified requester",
                "external": "an external reference",
                "unknown": "unknown",
            }
            reasons.append(
                "requester is " + " or ".join(names[value] for value in condition.requesters)
            )
        explanations.setdefault(row.approval_id, []).append(
            " and ".join(reasons) or "Required for all tickets"
        )
    resolved = []
    for definition in definitions:
        reasons = matched.get(definition.id)
        if not reasons:
            continue
        decision = approval_authority(definition.authority, caller, ticket.project_owner)
        scoped = (None,) if definition.scope == "ticket" else (targets or (None,))
        for target in scoped:
            target_id = target.id if target else None
            relevant = [
                grant
                for grant in grants
                if grant.approval_id == definition.id and grant.target_id == target_id
            ]
            status = "pending"
            accepted = None
            for grant in relevant:
                signer = signers.get(grant.signer_id)
                if grant.revoked or grant.source_session_id is not None:
                    status = "revoked"
                    continue
                if (
                    grant.policy_lineage != policy_lineage
                    or grant.policy_revision != policy_revision
                    or grant.authority_generation != authority_generation
                    or grant.context_generation != ticket.context_generation
                    or grant.lineage != ticket.lineage
                    or (
                        target
                        and (
                            grant.target_revision != target.revision
                            or grant.target_generation != target.generation
                        )
                    )
                ):
                    status = "stale"
                    continue
                if signer is None or not signer.available:
                    status = "unknown"
                    continue
                if (
                    signer.principal_id != grant.signer_id
                    or signer.identity_lineage != grant.signer_lineage
                    or not approval_authority(
                        definition.authority, signer, ticket.project_owner
                    ).eligible
                ):
                    status = "revoked"
                    continue
                status, accepted = "satisfied", grant
                break
            issue = None
            if not available:
                status, issue = "unknown", "Approval evaluation is paused or unavailable"
            elif definition.id in unknown:
                status, issue = "unknown", "A condition depends on unknown ticket classification"
            elif definition.scope == "deliverable_revision" and (
                target is None or not target.available
            ):
                status, issue = (
                    "unknown",
                    "Register an available deliverable revision before approval",
                )
            resolved.append(
                {
                    "key": definition.id,
                    "name": definition.name,
                    "scope": definition.scope,
                    "rule_ids": reasons,
                    "reasons": explanations[definition.id],
                    "status": status,
                    "target_id": target_id,
                    "revision": target.revision if target else None,
                    "eligible": decision.eligible and issue is None,
                    "action": "approve"
                    if decision.eligible and issue is None and status != "satisfied"
                    else None,
                    "unavailable_reason": issue or decision.reason,
                    "giver": accepted.signer_id if accepted and status == "satisfied" else None,
                    "given_at": accepted.given_at if accepted and status == "satisfied" else None,
                    "authority": definition.authority.model_dump(mode="json"),
                }
            )
    invalid_references = set(matched) - {item.id for item in definitions}
    return {
        "requirements": resolved,
        "invalid_references": sorted(invalid_references),
        "satisfied": available
        and not invalid_references
        and all(item["status"] == "satisfied" for item in resolved),
    }


def material_ticket_fingerprint(ticket: Any) -> str:
    """Compare material edits; validity additionally requires the durable context generation."""
    import hashlib
    import json

    labels = {item["key"]: item.get("value", "") for item in ticket.labels}
    context = {
        "title": ticket.title,
        "description": ticket.description,
        "requested_by": ticket.requested_by,
        "owner_id": ticket.owner_id,
        "kind": labels.get("kind"),
        "risk": labels.get("risk"),
    }
    return hashlib.sha256(
        json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def require_approval_capacity(
    definitions: Sequence[ApprovalDefinition],
    requirements: Sequence[ApprovalRequirement],
    *,
    owner_id: str | None,
    targets: Sequence[Mapping[str, Any]] = (),
    state: Mapping[str, Any] | None = None,
    policy_revision: int = 1,
    authority_generation: int = 1,
    policy_save: bool = False,
) -> None:
    """Reserve potential slots with the state encoder; never produce approval evidence."""
    import json

    from omnigent.factory.approval_state import (
        ApprovalState,
        StoredApprovalGrant,
        StoredApprovalTarget,
        encode_approval_state,
    )

    if (
        len(definitions) > APPROVAL_DEFINITIONS_MAX
        or len(requirements) > 32
        or len(targets) > APPROVAL_TARGETS_MAX
    ):
        raise OmnigentError(
            "Approval capacity input exceeds its bounds", code=ErrorCode.INVALID_INPUT
        )

    def encoded_size(value: str) -> int:
        try:
            return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
        except UnicodeError as exc:
            raise OmnigentError(
                "Approval inputs must be valid UTF-8", code=ErrorCode.INVALID_INPUT
            ) from exc

    def largest(values: Sequence[str]) -> str:
        return max(values, key=encoded_size) if values else "\x00" * 128

    def number(value: Any) -> int:
        return max(int(value) + APPROVAL_GRANTS_MAX + 2, (1 << 63) - 1)

    required_ids = {row.approval_id for row in requirements}
    selected = [item for item in definitions if item.id in required_ids]
    if required_ids - {item.id for item in selected}:
        raise OmnigentError("Requirements name an unknown approval", code=ErrorCode.INVALID_INPUT)
    candidate_targets = [
        StoredApprovalTarget.model_validate({**target, "generation": number(target["generation"])})
        for target in targets
    ]
    if (
        policy_save
        and not candidate_targets
        and any(item.scope == "deliverable_revision" for item in selected)
    ):
        candidate_targets = [
            StoredApprovalTarget(
                id="target", name="Target", revision="revision", generation=number(1)
            )
        ]
    slots = [
        (definition, target)
        for definition in selected
        for target in ([None] if definition.scope == "ticket" else candidate_targets)
    ]
    if len(slots) > APPROVAL_GRANTS_MAX:
        raise OmnigentError(
            f"These requirements and deliverables reserve {len(slots)} approval slots; "
            f"at most {APPROVAL_GRANTS_MAX} fit. Reduce requirements or deliverables.",
            code=ErrorCode.INVALID_INPUT,
        )
    source = state or {}
    lineage = source.get("lineage", "f" * 32)
    context = number(source.get("context_generation", 1))
    grants = []
    signer_lineage = "x" * (APPROVAL_SIGNER_LINEAGE_MAX_JSON_BYTES - 2)
    for previous in source.get("grants", []):
        if (
            not previous.get("revoked")
            and previous.get("context_generation") == source.get("context_generation")
            and previous.get("policy_revision") == policy_revision
            and previous.get("authority_generation") == authority_generation
            and encoded_size(previous["signer_lineage"]) > encoded_size(signer_lineage)
        ):
            signer_lineage = previous["signer_lineage"]
    signers = [owner_id] if owner_id else []
    for index, (definition, target) in enumerate(slots):
        authority = definition.authority
        ids = [
            *authority.member_ids,
            *([owner_id] if authority.owner_included and owner_id else []),
        ]
        if authority.project_roles:
            ids.append("\x00" * 128)
        signer = largest(ids)
        signers.append(signer)
        grants.append(
            StoredApprovalGrant(
                id=f"{index + 1:032x}",
                approval_id=definition.id,
                signer_id=signer,
                signer_lineage=signer_lineage,
                policy_lineage="f" * 32,
                source_session_id=None,
                origin_position=number(0),
                given_at=number(0),
                policy_revision=number(policy_revision),
                authority_generation=number(authority_generation),
                context_generation=context,
                lineage=lineage,
                target_id=target.id if target else None,
                target_revision=target.revision if target else None,
                target_generation=target.generation if target else None,
            )
        )
    reserved = ApprovalState(
        lineage=lineage,
        version=number(source.get("version", 0)),
        context_generation=context,
        material_fingerprint=source.get("material_fingerprint", "f" * 64),
        targets=candidate_targets,
        grants=grants,
    )
    operation = {
        "action": "register_target",
        "key": largest([item.id for item in selected]),
        "target_id": largest([target.id for target in candidate_targets]),
        "grant_id": "f" * 32,
        "actor": largest(signers),
    }
    try:
        encode_approval_state(
            {"state": reserved.model_dump(mode="json"), "operation": operation},
            max_bytes=APPROVAL_STATE_MAX_BYTES,
        )
    except ValueError as exc:
        raise OmnigentError(
            f"These approvals cannot all fit in the {APPROVAL_STATE_MAX_BYTES:,}-byte "
            "approval-state budget. Reduce requirements or deliverables before saving.",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
