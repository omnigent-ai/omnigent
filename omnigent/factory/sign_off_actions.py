"""Explicit ticket-wide sign-offs using the existing label policy and ticket audit."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import tickets
from omnigent.factory.access import FactoryCaller, creator_controls
from omnigent.factory.asks import ASK_EVENT
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.signoffs import (
    APPROVED_LABEL,
    OWNER_OK_LABEL,
    RISK_OK_LABEL,
    applies,
    current_decisions,
    given_sign_offs,
    label_values,
)
from omnigent.factory.ticket_store import Ticket, TicketChange, TicketEvent
from omnigent.factory.work_rules import (
    APPROVAL_NAMES,
    Approvers,
    WorkRules,
    project_work_rules,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.project_store import APPROVAL_MEMBERSHIP


@dataclass
class _Grants:
    legacy: set[str] = field(default_factory=set)
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)


def _eligible(caller: FactoryCaller, choices: Approvers, creator: bool) -> bool:
    if (
        caller.source_session_id is not None
        or caller.level_cap is not None
        or caller.level < LEVEL_EDIT
    ):
        return False
    # A team's Managers meet the owner role, as they have the creator's other controls.
    if "owner" in choices.roles and creator:
        return True
    if caller.is_owner:
        return False
    role = "manager" if caller.level == LEVEL_MANAGE else "editor"
    return role in choices.roles or caller.principal_id in choices.members


def _snapshot(caller: FactoryCaller, ticket: Ticket) -> str:
    context = {
        "project": caller.project.id,
        "owner": caller.project.user_id,
        "policy": factory_settings(caller.project.config),
        "membership": caller.project.config.get(APPROVAL_MEMBERSHIP),
        "ticket": ticket.id,
        "position": ticket.next_event_position,
        "labels": ticket.labels,
        "requester": ticket.requested_by,
        "viewer": caller.user_id,
        "session": caller.source_session_id,
    }
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


_APPROVAL_EVENT = "ticket_approval"


def _rules(factory: FactoryRuntime, project: Project) -> WorkRules:
    settings = factory_settings(project.config)
    rules = project_work_rules(settings)
    if not isinstance(rules, WorkRules):
        raise OmnigentError(rules.error, code=ErrorCode.CONFLICT)
    if not any(rule.approvers for rule in rules.approvals):
        return rules
    if not factory.uses_sql_sharing():
        raise OmnigentError("Approval delegation is unavailable", code=ErrorCode.CONFLICT)
    if not re.fullmatch("[0-9a-f]{32}", str(project.config.get(APPROVAL_MEMBERSHIP, ""))):
        raise OmnigentError("Approval membership unavailable", code=ErrorCode.CONFLICT)
    return rules


def _grants(
    factory: FactoryRuntime,
    project: Project,
    ticket_id: str,
    rules: WorkRules,
    session: Session | None = None,
) -> _Grants:
    if not any(rule.approvers or rule.id not in APPROVAL_NAMES for rule in rules.approvals):
        return _Grants()
    event = factory.tickets.latest_event(project.id, ticket_id, _APPROVAL_EVENT, session=session)
    if not event:
        return _Grants()
    payload = event.payload
    decisions = current_decisions(rules, project.config.get(APPROVAL_MEMBERSHIP), payload)
    members = {item["by"] for item in decisions.values() if item["by"] != project.user_id}
    if members:
        levels = factory.settings.approver_levels(project.id, members, session)
        decisions = {
            key: item
            for key, item in decisions.items()
            if item["by"] == project.user_id
            or (item["by"] in levels and levels[item["by"]] == item.get("level"))
        }
    return _Grants(
        legacy={
            rule.id
            for rule in rules.approvals
            if not rule.approvers
            and rule.id not in APPROVAL_NAMES
            and rule.id in payload["granted"]
        },
        decisions=decisions,
    )


def _view(
    caller: FactoryCaller,
    ticket: Ticket,
    rules: WorkRules,
    grants: _Grants,
    creator: bool,
) -> dict[str, Any]:
    values = label_values(ticket.labels)
    rows = []
    owner = creator
    for rule in rules.approval_rules():
        key = rule.id
        matches = applies(
            rules, rule, values, ticket.requested_by, caller.project.user_id, ticket.stage_id
        )
        custom = key not in APPROVAL_NAMES
        decision = grants.decisions.get(key)
        recorded = (
            decision is not None
            if rule.approvers
            else key in (grants.legacy if custom else values)
        )
        if rule.approvers:
            values.pop(key, None)
        if not matches and not recorded:
            continue
        commit = key in (APPROVED_LABEL, OWNER_OK_LABEL)
        reason = None
        action = None
        details: dict[str, Any] = {}
        if rule.approvers:
            details["approvers"] = rule.approvers.model_dump()
            if decision:
                details["approved_by"] = decision["by"]
                if owner or (
                    _eligible(caller, rule.approvers, creator) and caller.user_id == decision["by"]
                ):
                    action = "withdraw"
                else:
                    reason = (
                        "Only the signer, the project owner or on a team project a Manager "
                        "can withdraw"
                    )
                if commit:
                    values[key] = decision["sha"]
            else:
                if _eligible(caller, rule.approvers, creator):
                    action = "approve"
                else:
                    reason = "Only a selected approver with edit access can approve"
        elif commit:
            reason = "Commit actions need a verified reviewed head for each pull request"
        elif recorded:
            if owner:
                action = "withdraw"
        elif custom:
            if owner:
                action = "approve"
            else:
                reason = "Only the project owner, or on a team project a Manager, can decide"
        else:
            try:
                tickets.require_level(caller, LEVEL_EDIT)
                given_sign_offs(caller, (), [{"key": key, "value": ""}], creator=creator)
                action = "approve"
            except OmnigentError as exc:
                reason = exc.message
        rows.append(
            {
                **details,
                "id": key,
                # Deprecated response aliases; remove in 0.30.0.
                "key": key,
                "enabled": True,
                "required": True,
                "name": rule.name,
                "stages": list(
                    dict.fromkeys(stage for condition in rule.when for stage in condition.stages)
                ),
                "ask_at": rule.ask_at,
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
        "membership": caller.project.config.get(APPROVAL_MEMBERSHIP),
        "last_position": ticket.next_event_position - 1,
        "approvals": rows,
        "pending": sorted(
            [row for row in rows if not row["recorded"]],
            key=lambda row: row["id"] != RISK_OK_LABEL,
        ),
        "stored_commits": [
            # Deprecated key response alias; remove in 0.30.0.
            {"id": key, "key": key, "sha": values[key], "freshness": "unverified"}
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
    rules = _rules(factory, caller.project)
    grants = _grants(factory, caller.project, ticket.id, rules)
    return _view(caller, ticket, rules, grants, creator_controls(factory, caller, needed=True))


def approve_sign_off(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    id: str,
    snapshot: str,
    withdraw: bool = False,
    sha: str | None = None,
) -> dict[str, Any]:
    """Give one still-pending ticket-wide sign-off, or refuse a changed view atomically."""
    tickets.require_level(caller, LEVEL_EDIT)
    if caller.source_session_id is not None:
        raise OmnigentError("Only a person can give this sign-off", code=ErrorCode.FORBIDDEN)
    key = id
    custom = key not in APPROVAL_NAMES
    if custom and not re.fullmatch(r"[a-f0-9]{32}", key):
        raise OmnigentError("This sign-off action is unavailable", code=ErrorCode.INVALID_INPUT)
    needs_sha = key in (APPROVED_LABEL, OWNER_OK_LABEL) and not withdraw
    if (needs_sha and not re.fullmatch("[0-9a-f]{40}", sha or "")) or (
        not needs_sha and sha is not None
    ):
        raise OmnigentError(
            "Supply a full commit SHA only for commit approvals", code=ErrorCode.INVALID_INPUT
        )
    current = caller
    # Read before the transaction; check_project rechecks who is acting under the lock.
    creator = creator_controls(factory, caller, needed=True)
    rules: WorkRules | None = None
    grants = _Grants()

    def check_project(session: Session, project: Project) -> None:
        nonlocal current, rules, grants, creator
        current, reads = tickets._approval_context(
            factory, caller, project, session, (), creator=creator
        )
        creator = reads.creator
        rules = _rules(factory, project)
        selected = next((rule for rule in rules.approvals if rule.id == key), None)
        if not (selected and selected.approvers) and (custom or withdraw) and not creator:
            raise OmnigentError(
                "Only the project owner, or on a team project a Manager, can decide",
                code=ErrorCode.FORBIDDEN,
            )
        grants = _grants(factory, project, ticket_id, rules, session)

    def edit(_project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        assert rules is not None
        view = _view(current, ticket, rules, grants, creator)
        row = next((r for r in view["approvals"] if r["id"] == key), None)
        if not row or snapshot != view["snapshot"]:
            raise OmnigentError(
                "The ticket or its requirements changed; reload before signing off",
                code=ErrorCode.CONFLICT,
            )
        if row["action"] != ("withdraw" if withdraw else "approve"):
            raise OmnigentError("Approval action unavailable", code=ErrorCode.FORBIDDEN)
        if custom or "approvers" in row:
            if "approvers" in row:
                if withdraw:
                    del grants.decisions[key]
                else:
                    grants.decisions[key] = {
                        "revision": row["approvers"]["revision"],
                        "by": current.user_id,
                        "level": current.level,
                        "sha": sha,
                    }
            elif withdraw:
                grants.legacy.remove(key)
            else:
                grants.legacy.add(key)
            return TicketChange(
                events=[
                    (
                        _APPROVAL_EVENT,
                        {
                            "id": key,
                            "name": row["name"],
                            "approved": not withdraw,
                            "granted": sorted(grants.legacy),
                            "membership": current.project.config.get(APPROVAL_MEMBERSHIP),
                            "decisions": grants.decisions,
                        },
                    )
                ]
            )
        labels = tickets.labels_after(
            ticket.labels,
            [] if withdraw else [{"key": key, "value": ""}],
            [key] if withdraw else [],
        )
        # Deprecated key event alias; remove in 0.30.0.
        marker = {"id": key, "key": key, "scope": "ticket", "snapshot": snapshot}
        payload: dict[str, Any] = {"sign_off": marker}
        if withdraw:
            marker["action"] = "withdraw"
        else:
            settled = tickets._settle(
                current,
                tickets._Reads(creator=creator),
                before=ticket.labels,
                after=labels,
                requested_by=ticket.requested_by,
                stage_id=ticket.stage_id,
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
    factory.queue_usage(
        "ticket.approved",
        project_id=caller.project.id,
        user_id=None if caller.source_session_id else caller.user_id,
        session_id=caller.source_session_id,
        author=caller.author_kind,
        subject_id=result[0].id,
        props={
            "action": "withdraw" if withdraw else "approve",
            "kind": "custom" if custom else "builtin",
        },
    )
    assert rules is not None
    return _view(current, result[0], rules, grants, creator)
