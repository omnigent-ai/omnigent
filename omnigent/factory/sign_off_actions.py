"""Explicit ticket-wide sign-offs using the existing label policy and ticket audit."""

from __future__ import annotations

import hashlib
import json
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
    given_sign_offs,
    label_values,
    pending_sign_offs,
)
from omnigent.factory.ticket_store import Ticket, TicketChange, TicketEvent
from omnigent.factory.work_rules import claims_approval_policy
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.project_store import FACTORY_APPROVAL_HISTORY_KEY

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


def _view(caller: FactoryCaller, ticket: Ticket) -> dict[str, Any]:
    pending = pending_sign_offs(
        ticket.labels,
        requested_by=ticket.requested_by,
        owner=caller.project.user_id,
        settings=factory_settings(caller.project.config),
    )
    requirements = []
    for key in pending:
        reason = None
        try:
            tickets.require_level(caller, LEVEL_EDIT)
            # Validate authority without writing; commit actions remain unavailable.
            value = "0" * 40 if key == OWNER_OK_LABEL else ""
            given_sign_offs(caller, (), [{"key": key, "value": value}])
        except OmnigentError as exc:
            reason = exc.message
        eligible = reason is None
        if key not in TICKET_ACTIONS:
            reason = reason or "Commit actions need a verified reviewed head for each pull request"
        requirements.append(
            {
                "key": key,
                "scope": "ticket" if key in TICKET_ACTIONS else "commit",
                "eligible": eligible,
                "action": "approve" if eligible and key in TICKET_ACTIONS else None,
                "unavailable_reason": reason,
            }
        )
    values = label_values(ticket.labels)
    return {
        "snapshot": _snapshot(caller, ticket),
        "last_position": ticket.next_event_position - 1,
        "pending": requirements,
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
    if _uses_approval_policy(caller):
        if not factory.approval_policies_enabled():
            raise OmnigentError(
                "Explicit approval policies are unavailable on this deployment",
                code=ErrorCode.CONFLICT,
            )
        from omnigent.factory.approval_actions import ticket_approval_action

        return ticket_approval_action(factory, caller, ticket_id)
    return _view(caller, tickets._found(factory, caller, ticket_id))


def _uses_approval_policy(caller: FactoryCaller) -> bool:
    return FACTORY_APPROVAL_HISTORY_KEY in caller.project.config or claims_approval_policy(
        factory_settings(caller.project.config)
    )


def approve_sign_off(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    key: str | None,
    snapshot: str,
    action: str = "approve",
    target_id: str | None = None,
    grant_id: str | None = None,
    target_name: str | None = None,
    revision: str | None = None,
) -> dict[str, Any]:
    """Give one still-pending ticket-wide sign-off, or refuse a changed view atomically."""
    tickets.require_level(caller, LEVEL_READ if action == "revoke" else LEVEL_EDIT)
    if _uses_approval_policy(caller):
        if not factory.approval_policies_enabled():
            raise OmnigentError(
                "Explicit approval policies are unavailable on this deployment",
                code=ErrorCode.CONFLICT,
            )
        from omnigent.factory.approval_actions import ticket_approval_action

        return ticket_approval_action(
            factory,
            caller,
            ticket_id,
            key=key,
            snapshot=snapshot,
            action=action,
            target_id=target_id,
            grant_id=grant_id,
            target_name=target_name,
            revision=revision,
        )
    if action != "approve" or any(
        value is not None for value in (target_id, grant_id, target_name, revision)
    ):
        raise OmnigentError(
            "This action needs an owner-configured approval policy", code=ErrorCode.INVALID_INPUT
        )
    if caller.source_session_id is not None:
        raise OmnigentError("Only a person can give this sign-off", code=ErrorCode.FORBIDDEN)
    if key not in TICKET_ACTIONS:
        raise OmnigentError("This sign-off action is unavailable", code=ErrorCode.INVALID_INPUT)
    current = caller

    def check_project(session: Session, project: Project) -> None:
        nonlocal current
        if not factory.project_active(project):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        level = factory.project_level(project, caller.user_id, session=session)
        current = replace(caller, project=project, level=level or 0)
        tickets.require_level(current, LEVEL_EDIT)
        if _uses_approval_policy(current):
            raise OmnigentError(
                "Approval policy changed; reload before signing", code=ErrorCode.CONFLICT
            )

    def edit(_project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        view = _view(current, ticket)
        if snapshot != view["snapshot"] or key not in {item["key"] for item in view["pending"]}:
            raise OmnigentError(
                "The ticket or its requirements changed; reload before signing off",
                code=ErrorCode.CONFLICT,
            )
        settled = tickets._settle(
            current,
            tickets._Reads(),
            before=ticket.labels,
            after=tickets.labels_after(ticket.labels, [{"key": key, "value": ""}], []),
            requested_by=ticket.requested_by,
            latest_ask=latest,
            comment=None,
            explicit=False,
        )
        payload: dict[str, Any] = {
            "changes": {"labels": settled.labels},
            "sign_off": {"key": key, "scope": "ticket", "snapshot": snapshot},
        }
        if settled.cleared_by is not None:
            payload["cleared_by"] = settled.cleared_by
        return TicketChange(
            labels=settled.labels,
            latest_update=f"Gave {key} sign-off",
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
            latest_kind=ASK_EVENT,
        )
    if result is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    factory.ticket_events_written(result[0], result[1])
    return _view(current, result[0])
