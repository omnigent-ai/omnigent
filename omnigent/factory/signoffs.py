"""Sign-off labels, who may give each, and their approval conditions.

A sign-off is a label that lets a ticket go ahead:

- ``product-ok``, ``risk-ok`` and ``push-ok``: a person, never an agent, with
  Manager access or more;
- ``owner-ok``: the project's owner in person, or on a team project a Manager in
  person, naming the commit it accepts;
- ``approved``: a Manager in person, or the session of a configured reviewer acting
  for an owner or Manager, naming the commit reviewed.

Adding a sign-off, or changing its value, gives it. Removing one needs only the
access to edit labels, since it can only hold a ticket back. Approval filters do not change
label permissions. Removing or changing ``risk`` needs
what ``risk-ok`` needs, or the reviewer's session, and changing ``kind`` after filing
needs a Manager in person, or the session of the router or the reviewer.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller, manager_in_person
from omnigent.factory.ticket_kinds import normalize_kind
from omnigent.factory.work_rules import (
    ApprovalRule,
    InvalidWorkRules,
    WorkRules,
    project_work_rules,
)
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.project_store import APPROVAL_MEMBERSHIP

NEEDS_HUMAN_LABEL = "needs-human"
KIND_LABEL = "kind"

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


def applies(
    rules: WorkRules,
    rule: ApprovalRule,
    values: Mapping[str, str],
    requested_by: str | None,
    owner: str | None,
    stage_id: str,
) -> bool:
    """Match one approval once even when multiple conditions apply."""
    kind = normalize_kind(values.get(KIND_LABEL, ""))
    requesters = {"any", "owner" if requested_by == owner else "non_owner"}
    if is_outside_requester(requested_by):
        requesters.add("external")
    return any(
        (
            all(item.id != kind for item in rules.kinds)
            if condition.no_kind
            else not condition.kinds or kind in condition.kinds
        )
        and (not condition.stages or stage_id in condition.stages)
        and condition.requester in requesters
        and (condition.risk is None or condition.risk == (RISK_LABEL in values))
        and all(label.matches(values) for label in condition.labels or ())
        for condition in rule.when
    )


def current_decisions(
    rules: WorkRules, membership: str | None, payload: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Filter the latest trusted approval event against current policy and membership."""
    if not membership or payload.get("membership") != membership:
        return {}
    decisions = {}
    for rule in rules.approvals:
        decision = payload.get("decisions", {}).get(rule.id)
        if rule.approvers and decision and decision["revision"] == rule.approvers.revision:
            decisions[rule.id] = decision
    return decisions


def pending_sign_offs(
    labels: Iterable[Mapping[str, Any]],
    *,
    requested_by: str | None,
    owner: str | None,
    stage_id: str,
    previous_stage_id: str | None = None,
    agent_ask: bool = True,
    settings: Mapping[str, Any] | None = None,
    rules: WorkRules | InvalidWorkRules | None = None,
) -> list[str]:
    """Sign-offs still owed at either stage of a write, in :data:`SIGN_OFFS` order."""
    values = label_values(labels)
    if rules is None:
        rules = project_work_rules(settings or {})
    if not isinstance(rules, WorkRules):
        return [OWNER_OK_LABEL] if agent_ask and OWNER_OK_LABEL not in values else []
    required = {
        rule.id
        for rule in rules.approval_rules()
        if not rule.approvers
        and any(
            applies(rules, rule, values, requested_by, owner, stage)
            for stage in (stage_id, previous_stage_id)
            if stage is not None
        )
    }
    return [key for key in SIGN_OFFS if key in required and key not in values]


def _forbidden(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


def given_sign_offs(
    caller: FactoryCaller,
    before: Iterable[Mapping[str, Any]],
    after: Iterable[Mapping[str, Any]],
    *,
    from_reviewer: bool = False,
    from_router: bool = False,
    filing: bool = False,
    creator: bool,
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
    if given:
        from omnigent.factory.project_settings import factory_settings

        rules = project_work_rules(factory_settings(caller.project.config))
        if (not isinstance(rules, WorkRules) and APPROVAL_MEMBERSHIP in caller.project.config) or (
            isinstance(rules, WorkRules)
            and any(rule.approvers and rule.id in given for rule in rules.approvals)
        ):
            raise _forbidden("Use the ticket approval action instead of adding a sign-off label")
    person = caller.source_session_id is None
    manager = manager_in_person(caller)
    reviewer = from_reviewer and caller.level_cap is None and caller.level >= LEVEL_MANAGE
    if RISK_LABEL in old and new.get(RISK_LABEL) != old[RISK_LABEL] and not (manager or reviewer):
        raise _forbidden(
            f"Only the project owner, a Manager or the reviewer can remove or change {RISK_LABEL}"
        )
    if new.get(KIND_LABEL) != old.get(KIND_LABEL) and not (
        filing or manager or reviewer or (from_router and caller.is_owner)
    ):
        raise _forbidden(
            f"Only the project owner, a Manager, the Lead or the reviewer can set {KIND_LABEL}"
        )
    for key in given:
        if key in MANAGER_SIGN_OFFS:
            if not person:
                raise _forbidden(f"Only a person can add {key}, not an agent")
            if caller.level < LEVEL_MANAGE:
                raise _forbidden(f"Only the project owner or a Manager can add {key}")
        elif key == OWNER_OK_LABEL and not creator:
            raise _forbidden(
                f"Only the project owner, or on a team project a Manager, in person, can add {key}"
            )
        elif key == APPROVED_LABEL and not (manager or reviewer):
            raise _forbidden(f"Only a Manager in person or the project's reviewer can set {key}")
        if key in (OWNER_OK_LABEL, APPROVED_LABEL) and not _SHA.fullmatch(new[key]):
            raise OmnigentError(
                f"{key} must be the full 40-character lowercase commit SHA",
                code=ErrorCode.INVALID_INPUT,
            )
    return given
