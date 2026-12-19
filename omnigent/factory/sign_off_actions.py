"""Explicit ticket-wide sign-offs using the existing label policy and ticket audit."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from typing import Any

from sqlalchemy.orm import Session

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.asks import ASK_EVENT
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.signoffs import (
    APPROVED_LABEL,
    OWNER_OK_LABEL,
    PRODUCT_OK_LABEL,
    RISK_OK_LABEL,
    applies,
    given_sign_offs,
    label_values,
)
from omnigent.factory.ticket_store import Ticket, TicketChange, TicketEvent
from omnigent.factory.work_rules import (
    APPROVAL_NAMES,
    WorkRules,
    default_work_rules,
    project_work_rules,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ

TICKET_ACTIONS = (PRODUCT_OK_LABEL, RISK_OK_LABEL)


def _snapshot(caller: FactoryCaller, ticket: Ticket) -> str:
    context = {
        "project": caller.project.id,
        "owner": caller.project.user_id,
        "policy": factory_settings(caller.project.config),
        "ticket": ticket.id,
        "position": ticket.next_event_position,
        "labels": ticket.labels,
        "requester": ticket.requested_by,
        "viewer": caller.user_id,
        "session": caller.source_session_id,
    }
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


_APPROVAL_EVENT = "ticket_approval"


def _rules(project: Project) -> WorkRules:
    rules = project_work_rules(factory_settings(project.config))
    if not isinstance(rules, WorkRules):
        # Match ask routing during owner repair. Invalid work rules still block landing.
        return default_work_rules()
    return rules


def _grants(
    factory: FactoryRuntime,
    project: Project,
    ticket_id: str,
    rules: WorkRules,
    session: Session | None = None,
) -> set[str]:
    if not any(rule.key not in APPROVAL_NAMES for rule in rules.approvals or ()):
        return set()
    event = factory.tickets.latest_event(project.id, ticket_id, _APPROVAL_EVENT, session=session)
    return set(event.payload["granted"]) if event else set()


def _view(
    caller: FactoryCaller, ticket: Ticket, rules: WorkRules, grants: set[str]
) -> dict[str, Any]:
    values = label_values(ticket.labels)
    rows = []
    owner = caller.is_owner and caller.source_session_id is None and caller.level >= LEVEL_EDIT
    for rule in rules.approval_rules():
        key = rule.key
        matches = applies(rule, values, ticket.requested_by, caller.project.user_id)
        custom = key not in APPROVAL_NAMES
        recorded = key in (grants if custom else values)
        if not matches and not recorded:
            continue
        commit = key in (APPROVED_LABEL, OWNER_OK_LABEL)
        reason = None
        action = None
        if commit:
            reason = "Commit actions need a verified reviewed head for each pull request"
        elif recorded:
            if owner:
                action = "withdraw"
        elif custom:
            if owner:
                action = "approve"
            else:
                reason = "Only the project owner can decide this approval"
        else:
            try:
                tickets.require_level(caller, LEVEL_EDIT)
                given_sign_offs(caller, (), [{"key": key, "value": ""}])
                action = "approve"
            except OmnigentError as exc:
                reason = exc.message
        rows.append(
            {
                "key": key,
                "name": rule.name,
                "required": rule.required,
                "applies": matches,
                "recorded": recorded,
                "scope": "commit" if commit else "ticket",
                "eligible": action is not None,
                "action": action,
                "unavailable_reason": reason,
            }
        )
    return {
        "snapshot": _snapshot(caller, ticket),
        "last_position": ticket.next_event_position - 1,
        "approvals": rows,
        "pending": sorted(
            [
                row
                for row in rows
                if not row["recorded"] and row["key"] != APPROVED_LABEL and row["required"]
            ],
            key=lambda row: row["key"] != RISK_OK_LABEL,
        ),
        "stored_commits": [
            {"key": key, "sha": values[key], "freshness": "unverified"}
            for key in (APPROVED_LABEL, OWNER_OK_LABEL)
            if key in values
        ],
    }


def get_sign_offs(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str
) -> dict[str, Any]:
    """Report requirements and caller eligibility, independently of an open question."""
    tickets.require_level(caller, LEVEL_READ)
    ticket = tickets._found(factory, caller, ticket_id)
    rules = _rules(caller.project)
    return _view(caller, ticket, rules, _grants(factory, caller.project, ticket.id, rules))


def approve_sign_off(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    key: str,
    snapshot: str,
    withdraw: bool = False,
) -> dict[str, Any]:
    """Give one still-pending ticket-wide sign-off, or refuse a changed view atomically."""
    tickets.require_level(caller, LEVEL_EDIT)
    if caller.source_session_id is not None:
        raise OmnigentError("Only a person can give this sign-off", code=ErrorCode.FORBIDDEN)
    custom = key not in TICKET_ACTIONS
    if custom and not re.fullmatch(r"[a-f0-9]{32}", key):
        raise OmnigentError("This sign-off action is unavailable", code=ErrorCode.INVALID_INPUT)
    current = caller
    rules: WorkRules | None = None
    grants: set[str] = set()

    def check_project(session: Session, project: Project) -> None:
        nonlocal current, rules, grants
        if not factory.project_active(project):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        level = factory.project_level(project, caller.user_id, session=session)
        current = replace(caller, project=project, level=level or 0)
        tickets.require_level(current, LEVEL_EDIT)
        if (custom or withdraw) and not current.is_owner:
            raise OmnigentError("Only the project owner can decide", code=ErrorCode.FORBIDDEN)
        rules = _rules(project)
        grants = _grants(factory, project, ticket_id, rules, session)

    def edit(_project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        assert rules is not None
        view = _view(current, ticket, rules, grants)
        row = next((r for r in view["approvals"] if r["key"] == key), None)
        if not row or snapshot != view["snapshot"]:
            raise OmnigentError(
                "The ticket or its requirements changed; reload before signing off",
                code=ErrorCode.CONFLICT,
            )
        if row["action"] != ("withdraw" if withdraw else "approve"):
            raise OmnigentError("Approval action unavailable", code=ErrorCode.FORBIDDEN)
        if custom:
            grants.intersection_update(rule.key for rule in rules.approvals or ())
            if withdraw:
                grants.remove(key)
            else:
                grants.add(key)
            return TicketChange(
                events=[
                    (
                        _APPROVAL_EVENT,
                        {
                            "id": key,
                            "name": row["name"],
                            "approved": not withdraw,
                            "granted": sorted(grants),
                        },
                    )
                ]
            )
        labels = tickets.labels_after(
            ticket.labels,
            [] if withdraw else [{"key": key, "value": ""}],
            [key] if withdraw else [],
        )
        marker = {"key": key, "scope": "ticket", "snapshot": snapshot}
        payload: dict[str, Any] = {"sign_off": marker}
        if withdraw:
            marker["action"] = "withdraw"
        elif row["required"]:
            settled = tickets._settle(
                current,
                tickets._Reads(),
                before=ticket.labels,
                after=labels,
                requested_by=ticket.requested_by,
                latest_ask=latest,
                comment=None,
                explicit=False,
            )
            labels = settled.labels
            if settled.cleared_by is not None:
                payload["cleared_by"] = settled.cleared_by
        payload["changes"] = {"labels": labels}
        return TicketChange(
            labels=labels,
            latest_update=f"{'Withdrew' if withdraw else 'Gave'} {key} sign-off",
            payload=payload,
        )

    with tickets._store_errors():
        result = factory.tickets.edit_ticket(
            caller.project.id,
            ticket_id,
            actor=caller.actor,
            edit=edit,
            lock_project=True,
            check_project=check_project,
            latest_kind=None if custom or withdraw else ASK_EVENT,
        )
    if result is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    factory.ticket_events_written(result[0], result[1])
    assert rules is not None
    return _view(current, result[0], rules, grants)
