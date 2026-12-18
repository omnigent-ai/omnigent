"""Sign-off labels, who may give each, and the land gate they feed.

A sign-off is a label that lets a ticket go ahead:

- ``product-ok``, ``risk-ok`` and ``push-ok``: a person, never an agent, with
  Manager access or more;
- ``owner-ok``: the project's owner in person, naming the commit it accepts;
- ``approved``: the owner in person, or the session of a configured reviewer acting
  for an owner or Manager, naming the commit reviewed.

Adding a sign-off, or changing its value, gives it. Removing one needs only the
access to edit labels, since it can only hold a ticket back. The labels that decide
which sign-offs a ticket owes are guarded too: removing or changing ``risk`` needs
what ``risk-ok`` needs, or the reviewer's session, and setting, changing or removing
``kind`` needs a Manager in person, or the session of the router or the reviewer.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.stages import Stage
from omnigent.factory.ticket_kinds import DEFAULT_LANDING_KINDS, normalize_kind
from omnigent.factory.work_rules import (
    WORK_RULES_SETTING,
    ApprovalWorkRules,
    has_default_landing,
    landing_policy,
    project_work_rules,
)
from omnigent.server.auth import LEVEL_MANAGE

NEEDS_HUMAN_LABEL = "needs-human"
KIND_LABEL = "kind"
KINDS = DEFAULT_LANDING_KINDS
FEATURE_KIND = "feature"
RISK_LABEL = "risk"
RISK_OK_LABEL = "risk-ok"
PRODUCT_OK_LABEL = "product-ok"
PUSH_OK_LABEL = "push-ok"
OWNER_OK_LABEL = "owner-ok"
APPROVED_LABEL = "approved"
#: Sign-offs that answer an ask routed to the person who adds them.
GATE_LABELS = (RISK_OK_LABEL, PRODUCT_OK_LABEL, OWNER_OK_LABEL, PUSH_OK_LABEL)
MANAGER_SIGN_OFFS = frozenset({RISK_OK_LABEL, PRODUCT_OK_LABEL, PUSH_OK_LABEL})
SIGN_OFFS = (*GATE_LABELS, APPROVED_LABEL)
#: Requesters outside the project, such as the author of an imported pull request.
OUTSIDE_REQUESTER_PREFIX = "github:"
_SHA = re.compile(r"[0-9a-f]{40}")


def label_values(labels: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Each label's value by key; a bare label's value is ``""``."""
    return {str(label.get("key")): str(label.get("value") or "") for label in labels}


def is_outside_requester(requested_by: str | None) -> bool:
    return bool(requested_by) and str(requested_by).startswith(OUTSIDE_REQUESTER_PREFIX)


def pending_sign_offs(
    labels: Iterable[Mapping[str, Any]],
    *,
    requested_by: str | None,
    owner: str | None,
    settings: Mapping[str, Any] | None = None,
) -> list[str]:
    """The sign-offs a ticket still owes, in :data:`GATE_LABELS` order."""
    values = label_values(labels)
    policy_settings = settings or {}
    configured = project_work_rules(policy_settings)
    if isinstance(configured, ApprovalWorkRules):
        from omnigent.factory.approval_policy import (
            SignerFacts,
            TicketApprovalFacts,
            evaluate_approvals,
        )

        evaluation = evaluate_approvals(
            configured.approvals,
            configured.requirements,
            policy_revision=configured.semantic_revision,
            policy_lineage=configured.policy_lineage,
            configured_kinds=frozenset(kind.id for kind in configured.kinds),
            authority_generation=configured.authority_generation,
            ticket=TicketApprovalFacts(
                owner, requested_by, values.get(KIND_LABEL), values.get(RISK_LABEL), 0, ""
            ),
            signers={},
            caller=SignerFacts(None, False, None, False),
        )
        return list(dict.fromkeys(item["key"] for item in evaluation["requirements"]))
    # Unreadable policy cannot remove the human gates that predate work rules.
    if project_work_rules(policy_settings).error:
        policy_settings = {}
    profile, _ = landing_policy(values.get(KIND_LABEL, ""), requested_by, owner, policy_settings)
    required = set(profile.requires)
    if RISK_LABEL in values:
        required.add(RISK_OK_LABEL)
    if is_outside_requester(requested_by):
        required.add(OWNER_OK_LABEL)
    # Landing blocks, review and commit matching never change a human ask's routing.
    return [key for key in GATE_LABELS if key in required and key not in values]


def _forbidden(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


def given_sign_offs(
    caller: FactoryCaller,
    before: Iterable[Mapping[str, Any]],
    after: Iterable[Mapping[str, Any]],
    *,
    from_reviewer: bool = False,
    from_router: bool = False,
) -> list[str]:
    """The sign-offs *caller* gives by changing a ticket's labels from *before* to *after*.

    :param from_reviewer: The caller's verified session works as an identity the
        owner chose as one of the project's reviewers.
    :param from_router: The caller's verified session works as the identity that
        receives the project's routed events, by default its Lead.
    :raises OmnigentError: ``FORBIDDEN`` for a sign-off, or a change to ``risk`` or
        ``kind``, that isn't the caller's to make; ``INVALID_INPUT`` for ``owner-ok``
        or ``approved`` without a full commit.
    """
    old, new = label_values(before), label_values(after)
    given = [key for key in SIGN_OFFS if key in new and new[key] != old.get(key)]
    person = caller.source_session_id is None
    owner_in_person = person and caller.is_owner
    manager_in_person = person and caller.level >= LEVEL_MANAGE
    reviewer = from_reviewer and caller.level_cap is None and caller.level >= LEVEL_MANAGE
    if (
        RISK_LABEL in old
        and new.get(RISK_LABEL) != old[RISK_LABEL]
        and not (manager_in_person or reviewer)
    ):
        raise _forbidden(
            f"Only the project owner, a Manager or the reviewer can remove or change {RISK_LABEL}"
        )
    if new.get(KIND_LABEL) != old.get(KIND_LABEL) and not (
        manager_in_person or reviewer or (from_router and caller.is_owner)
    ):
        raise _forbidden(
            f"Only the project owner, a Manager, the Lead or the reviewer can set {KIND_LABEL}"
        )
    from omnigent.factory.project_settings import factory_settings

    # Older clients still present these reserved labels as trusted sign-offs.
    for key in given:
        if key in MANAGER_SIGN_OFFS:
            if not person:
                raise _forbidden(f"Only a person can add {key}, not an agent")
            if caller.level < LEVEL_MANAGE:
                raise _forbidden(f"Only the project owner or a Manager can add {key}")
        elif key == OWNER_OK_LABEL and not (caller.is_owner and person):
            raise _forbidden(f"Only the project owner, in person, can add {key}")
        elif key == APPROVED_LABEL and not (owner_in_person or reviewer):
            raise _forbidden(f"Only the project owner or its reviewer can set {key}")
        if key in (OWNER_OK_LABEL, APPROVED_LABEL) and not _SHA.fullmatch(new[key]):
            raise OmnigentError(
                f"{key} must be the full 40-character lowercase commit SHA",
                code=ErrorCode.INVALID_INPUT,
            )
    if isinstance(project_work_rules(factory_settings(caller.project.config)), ApprovalWorkRules):
        return []
    return given


@dataclass(frozen=True)
class LandDecision:
    """Whether a ticket may land, and every reason it may not."""

    may_land: bool
    reasons: tuple[str, ...]


def land_gate(
    labels: Iterable[Mapping[str, Any]],
    *,
    stage: Stage | None,
    requested_by: str | None,
    owner: str | None,
    sha: str | None = None,
    settings: Mapping[str, Any] | None = None,
) -> LandDecision:
    """Whether a ticket with *labels*, in *stage*, may land commit *sha* (or its approved one).

    The labels are trusted as written, since each write checks who gives a sign-off.
    """
    values = label_values(labels)
    configured = project_work_rules(settings or {})
    if isinstance(configured, ApprovalWorkRules):
        reasons = []
        if stage is None or stage.is_complete:
            reasons.append("The ticket stage does not allow landing")
        if NEEDS_HUMAN_LABEL in values:
            reasons.append("The ticket is waiting on a person")
        try:
            kind = configured.kind(values.get(KIND_LABEL, ""))
            profile = kind.land.owner if requested_by == owner else kind.land.non_owner
            if profile is None or not profile.allowed:
                reasons.append("Work rules block landing for this kind and requester")
        except OmnigentError:
            reasons.append("Choose a configured ticket kind")
        if pending_sign_offs(labels, requested_by=requested_by, owner=owner, settings=settings):
            reasons.append("Required approvals need the trusted ticket approval evaluation")
        return LandDecision(not reasons, tuple(reasons))
    approved = values.get(APPROVED_LABEL)
    commit = sha or approved
    reasons: list[str] = []
    if stage is None:
        reasons.append("The ticket's stage isn't one of the project's stages")
    elif stage.is_complete:
        reasons.append("The ticket is already complete")
    if NEEDS_HUMAN_LABEL in values:
        reasons.append(f"The ticket is waiting on a person ({NEEDS_HUMAN_LABEL})")
    if not approved:
        reasons.append(
            f"It isn't approved: the reviewer or the owner sets {APPROVED_LABEL} "
            "to the commit reviewed"
        )
    elif sha is not None and approved != sha:
        reasons.append(f"{APPROVED_LABEL} names {approved[:12]}, not {sha[:12]}")
    if RISK_LABEL in values and RISK_OK_LABEL not in values:
        reasons.append(
            f"It has {RISK_LABEL}: {values[RISK_LABEL]}; a Manager must add {RISK_OK_LABEL}"
        )
    profile, issue = landing_policy(
        values.get(KIND_LABEL, ""), requested_by, owner, settings or {}
    )
    explicit = (
        settings is not None
        and WORK_RULES_SETTING in settings
        and not has_default_landing(settings)
    )
    if explicit:
        if issue:
            reasons.append(issue)
        for requirement in (PRODUCT_OK_LABEL, RISK_OK_LABEL, OWNER_OK_LABEL):
            if requirement not in profile.requires:
                continue
            if requirement == RISK_OK_LABEL and RISK_LABEL in values:
                continue
            if requirement == OWNER_OK_LABEL:
                if is_outside_requester(requested_by):
                    continue
                missing = not commit or values.get(requirement) != commit
            else:
                missing = requirement not in values
            if missing:
                reasons.append(
                    f"Work rules for kind {normalize_kind(values.get(KIND_LABEL, ''))!r} "
                    f"require {requirement}"
                )
    elif requested_by != owner:
        kind = normalize_kind(values.get(KIND_LABEL, ""))
        if not profile.allowed:
            reasons.append(
                f"The owner didn't request it, so it needs a {KIND_LABEL} label "
                f"({', '.join(KINDS)})"
            )
        elif kind == FEATURE_KIND and PRODUCT_OK_LABEL not in values:
            reasons.append(
                f"It's a feature someone other than the owner requested; a Manager must "
                f"add {PRODUCT_OK_LABEL}"
            )
    if is_outside_requester(requested_by) and (not commit or values.get(OWNER_OK_LABEL) != commit):
        reasons.append(
            f"It came from outside the project ({requested_by}); the owner must set "
            f"{OWNER_OK_LABEL} to the commit that lands"
        )
    return LandDecision(not reasons, tuple(reasons))
