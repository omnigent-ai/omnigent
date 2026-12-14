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
from omnigent.factory.sign_off_config import default_sign_offs, sign_off_list
from omnigent.factory.signoffs import (
    APPROVED_LABEL,
    PRODUCT_OK_LABEL,
    RISK_OK_LABEL,
    given_sign_offs,
    pending_sign_offs,
    sign_off_policy,
    sign_off_values,
)
from omnigent.factory.ticket_store import Ticket, TicketChange, TicketEvent
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ

TICKET_ACTIONS = (PRODUCT_OK_LABEL, RISK_OK_LABEL)


class UnavailableSignOffAction(OmnigentError):
    """An unsupported action key, reported as request validation by HTTP routes."""

    def __init__(self, message: str = "This sign-off action is unavailable") -> None:
        super().__init__(message, code=ErrorCode.INVALID_INPUT)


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
    entries = {
        entry.id: entry
        for entry in sign_off_list(sign_off_policy(factory_settings(caller.project.config)))
    }
    ticket_actions = {
        key
        for key, entry in entries.items()
        if not entry.commit_bound
        and (
            not default_sign_offs(sign_off_policy(factory_settings(caller.project.config)))
            or key in TICKET_ACTIONS
        )
    }
    requirements = []
    for key in pending:
        reason = None
        try:
            tickets.require_level(
                caller,
                LEVEL_READ
                if not default_sign_offs(sign_off_policy(factory_settings(caller.project.config)))
                else LEVEL_EDIT,
            )
            # Validate authority without writing; commit actions remain unavailable.
            value = "0" * 40 if entries[key].commit_bound else ""
            given_sign_offs(
                caller,
                (),
                [{"key": key, "value": value}],
                settings=factory_settings(caller.project.config),
            )
        except OmnigentError as exc:
            reason = exc.message
        eligible = reason is None
        if key not in ticket_actions:
            reason = reason or "Commit actions need a verified reviewed head for each pull request"
        requirements.append(
            {
                "key": key,
                "name": entries[key].name,
                "scope": "ticket" if key in ticket_actions else "commit",
                "eligible": eligible,
                "action": "approve" if eligible and key in ticket_actions else None,
                "unavailable_reason": reason,
            }
        )
    values = sign_off_values(ticket.labels, factory_settings(caller.project.config))
    return {
        "snapshot": _snapshot(caller, ticket),
        "last_position": ticket.next_event_position - 1,
        "pending": requirements,
        "stored_commits": [
            {"key": key, "sha": values[key], "freshness": "unverified"}
            for key in (
                APPROVED_LABEL,
                *(entry.id for entry in entries.values() if entry.commit_bound),
            )
            if key in values
        ],
    }


def get_sign_offs(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str
) -> dict[str, Any]:
    """Report requirements and caller eligibility, independently of an open question."""
    tickets.require_level(caller, LEVEL_READ)
    return _view(caller, tickets._found(factory, caller, ticket_id))


def approve_sign_off(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    key: str,
    snapshot: str,
) -> dict[str, Any]:
    """Give one still-pending ticket-wide sign-off, or refuse a changed view atomically."""
    tickets.require_level(
        caller,
        LEVEL_READ
        if not default_sign_offs(sign_off_policy(factory_settings(caller.project.config)))
        else LEVEL_EDIT,
    )
    if caller.source_session_id is not None:
        raise OmnigentError("Only a person can give this sign-off", code=ErrorCode.FORBIDDEN)
    initial = {
        entry.id: entry
        for entry in sign_off_list(sign_off_policy(factory_settings(caller.project.config)))
    }
    if (
        key not in initial
        or initial[key].commit_bound
        or (
            default_sign_offs(sign_off_policy(factory_settings(caller.project.config)))
            and key not in TICKET_ACTIONS
        )
    ):
        raise UnavailableSignOffAction()
    current = caller

    def check_project(session: Session, project: Project) -> None:
        nonlocal current
        if not factory.project_active(project):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        level = factory.project_level(project, caller.user_id, session=session)
        current = replace(caller, project=project, level=level or 0)
        tickets.require_level(current, LEVEL_READ)

    def edit(_project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        entries = {
            entry.id: entry
            for entry in sign_off_list(sign_off_policy(factory_settings(current.project.config)))
        }
        if key not in entries or entries[key].commit_bound:
            raise UnavailableSignOffAction()
        view = _view(current, ticket)
        requirement = next((item for item in view["pending"] if item["key"] == key), None)
        if snapshot != view["snapshot"] or requirement is None:
            raise OmnigentError(
                "The ticket or its requirements changed; reload before signing off",
                code=ErrorCode.CONFLICT,
            )
        if requirement["action"] != "approve":
            if not requirement["eligible"]:
                raise OmnigentError(requirement["unavailable_reason"], code=ErrorCode.FORBIDDEN)
            raise UnavailableSignOffAction(
                requirement["unavailable_reason"] or "This sign-off action is unavailable"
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
            submitted={key},
            locked=True,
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
