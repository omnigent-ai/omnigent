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
from omnigent.factory.sign_off_config import (
    SIGN_OFFS_SETTING,
    configured_sign_offs,
    may_give,
    needs_provenance,
    sign_off_list,
)
from omnigent.factory.stages import Stage
from omnigent.factory.ticket_kinds import DEFAULT_LANDING_KINDS, normalize_kind
from omnigent.factory.work_rules import (
    WORK_RULES_SETTING,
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


def sign_off_policy(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Resolve the same fail-safe human policy for enforcement, asks and actions."""
    policy = dict(settings or {})
    if SIGN_OFFS_SETTING in policy and not configured_sign_offs(policy):
        policy.pop(SIGN_OFFS_SETTING)
    return {} if project_work_rules(policy).error else policy


def sign_off_values(
    labels: Iterable[Mapping[str, Any]], settings: Mapping[str, Any] | None
) -> dict[str, str]:
    """Custom sign-offs require server-recorded human provenance, including in mixed fleets."""
    custom = {
        entry.id for entry in sign_off_list(sign_off_policy(settings)) if needs_provenance(entry)
    }
    return label_values(
        label for label in labels if label.get("key") not in custom or label.get("signed_by")
    )


def pending_sign_offs(
    labels: Iterable[Mapping[str, Any]],
    *,
    requested_by: str | None,
    owner: str | None,
    settings: Mapping[str, Any] | None = None,
) -> list[str]:
    """The sign-offs a ticket still owes, in project-list order."""
    values = sign_off_values(labels, settings)
    policy_settings = sign_off_policy(settings)
    profile, _ = landing_policy(values.get(KIND_LABEL, ""), requested_by, owner, policy_settings)
    required = set(profile.requires)
    entries = sign_off_list(policy_settings)
    for entry in entries:
        if entry.required_when_label in values or (
            entry.required_for_outside_requesters and is_outside_requester(requested_by)
        ):
            required.add(entry.id)
    return [entry.id for entry in entries if entry.id in required and entry.id not in values]


def _forbidden(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


def protected_label_keys(settings: Mapping[str, Any]) -> set[str]:
    """Labels whose changes need current sign-off or classification authority."""
    entries = sign_off_list(sign_off_policy(settings))
    return {
        APPROVED_LABEL,
        KIND_LABEL,
        *GATE_LABELS,
        *(entry.id for entry in entries),
        *(entry.required_when_label for entry in entries if entry.required_when_label),
    }


def given_sign_offs(
    caller: FactoryCaller,
    before: Iterable[Mapping[str, Any]],
    after: Iterable[Mapping[str, Any]],
    *,
    from_reviewer: bool = False,
    from_router: bool = False,
    settings: Mapping[str, Any] | None = None,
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
    entries = sign_off_list(sign_off_policy(settings))
    protected = {entry.id: entry for entry in [*sign_off_list(), *entries]}
    given = [
        key for key in (*protected, APPROVED_LABEL) if key in new and new[key] != old.get(key)
    ]
    person = caller.source_session_id is None
    owner_in_person = person and caller.is_owner
    manager_in_person = person and caller.level >= LEVEL_MANAGE
    reviewer = from_reviewer and caller.level_cap is None and caller.level >= LEVEL_MANAGE
    for entry in entries:
        trigger = entry.required_when_label
        if (
            trigger in old
            and new.get(trigger) != old[trigger]
            and not (
                (
                    person
                    and may_give(
                        entry,
                        owner=caller.is_owner,
                        user_id=caller.principal_id,
                        level=caller.level,
                    )
                )
                or reviewer
            )
        ):
            raise _forbidden(
                f"Only a person who may give {entry.id}, or the reviewer, "
                f"can remove or change {trigger}"
            )
    if new.get(KIND_LABEL) != old.get(KIND_LABEL) and not (
        manager_in_person or reviewer or (from_router and caller.is_owner)
    ):
        raise _forbidden(
            f"Only the project owner, a Manager, the Lead or the reviewer can set {KIND_LABEL}"
        )
    for key in given:
        entry = protected.get(key)
        if entry is not None:
            if not person:
                raise _forbidden(f"Only a person can add {key}, not an agent")
            if not may_give(
                entry, owner=caller.is_owner, user_id=caller.principal_id, level=caller.level
            ):
                raise _forbidden(f"Only the project owner or a configured approver can add {key}")
        elif key == APPROVED_LABEL and not (owner_in_person or reviewer):
            raise _forbidden(f"Only the project owner or its reviewer can set {key}")
        if (
            key == APPROVED_LABEL or (entry is not None and entry.commit_bound)
        ) and not _SHA.fullmatch(new[key]):
            raise OmnigentError(
                f"{key} must be the full 40-character lowercase commit SHA",
                code=ErrorCode.INVALID_INPUT,
            )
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
    values = sign_off_values(labels, settings)
    original_settings = settings or {}
    original_profile, original_issue = landing_policy(
        values.get(KIND_LABEL, ""), requested_by, owner, settings or {}
    )
    settings = sign_off_policy(settings)
    approved = values.get(APPROVED_LABEL)
    commit = sha or approved
    reasons: list[str] = []
    if original_settings != settings:
        if original_issue:
            reasons.append(original_issue)
        elif not original_profile.allowed:
            reasons.append("Work rules do not allow landing this ticket kind for this requester")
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
    if configured_sign_offs(settings or {}):
        profile, issue = landing_policy(
            values.get(KIND_LABEL, ""), requested_by, owner, settings or {}
        )
        if issue:
            reasons.append(issue)
        if not profile.allowed and issue is None:
            reasons.append("Work rules do not allow landing this ticket kind for this requester")
        required = set(profile.requires)
        for entry in sign_off_list(settings):
            if entry.required_when_label in values or (
                entry.required_for_outside_requesters and is_outside_requester(requested_by)
            ):
                required.add(entry.id)
            if entry.id in required and (
                entry.id not in values
                or (entry.commit_bound and (not commit or values[entry.id] != commit))
            ):
                reasons.append(
                    f"Requires {entry.name} ({entry.id})"
                    + (" for the commit that lands" if entry.commit_bound else "")
                )
        return LandDecision(not reasons, tuple(reasons))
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
        for requirement in (PRODUCT_OK_LABEL, RISK_OK_LABEL, OWNER_OK_LABEL, PUSH_OK_LABEL):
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
