"""Optional, nonblocking ticket decisions by the project owner."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.project_settings import factory_enabled, factory_settings, ticket_approvals
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.signoffs import KIND_LABEL, RISK_LABEL, is_outside_requester, label_values
from omnigent.factory.ticket_kinds import normalize_kind
from omnigent.factory.ticket_store import Ticket, TicketChange, TicketEvent

_EVENT = "ticket_approval"


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    approved: bool
    revision: int
    last_position: int


def _view(project: Project, ticket: Ticket, latest: TicketEvent | None) -> dict[str, Any]:
    policy = ticket_approvals(factory_settings(project.config))
    # Each decision carries the bounded set of grants. Ordinary ticket edits never write it.
    granted = set(latest.payload["granted"]) if latest else set()
    labels = label_values(ticket.labels)
    rows = []
    for rule in policy.rules:
        matches = (
            (not rule.kind or rule.kind == normalize_kind(labels.get(KIND_LABEL, "")))
            and (not rule.risk or RISK_LABEL in labels)
            and (
                rule.requester == "any"
                or (rule.requester == "owner" and ticket.requested_by == project.user_id)
                or (rule.requester == "non_owner" and ticket.requested_by != project.user_id)
                or (rule.requester == "external" and is_outside_requester(ticket.requested_by))
            )
        )
        # Keep prior decisions visible and withdrawable after a condition stops matching.
        if matches or rule.id in granted:
            rows.append({**rule.model_dump(), "applies": matches, "approved": rule.id in granted})
    return {
        "revision": policy.revision,
        "last_position": ticket.next_event_position - 1,
        "rows": rows,
    }


def read(factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str) -> dict[str, Any]:
    ticket = tickets._found(factory, caller, ticket_id)
    latest = factory.tickets.latest_event(caller.project.id, ticket.id, _EVENT)
    return _view(caller.project, ticket, latest)


def decide(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str, decision: Decision
) -> dict[str, Any]:
    if not caller.is_owner or caller.source_session_id is not None:
        raise OmnigentError(
            "Only the project owner can decide approvals", code=ErrorCode.FORBIDDEN
        )

    def edit(project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        if (
            project is None
            or project.user_id != caller.user_id
            or not factory_enabled(project.config)
        ):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        view = _view(project, ticket, latest)
        selected = next((row for row in view["rows"] if row["id"] == decision.id), None)
        if (
            decision.revision != view["revision"]
            or decision.last_position != view["last_position"]
            or not selected
            or decision.approved == selected["approved"]
        ):
            raise OmnigentError(
                "Approvals changed. Refresh and try again.", code=ErrorCode.CONFLICT
            )
        selected["approved"] = decision.approved
        payload = {
            "id": decision.id,
            "name": selected["name"],
            "approved": decision.approved,
            "granted": [row["id"] for row in view["rows"] if row["approved"]],
        }
        return TicketChange(events=[(_EVENT, payload)])

    with tickets._store_errors():
        result = factory.tickets.edit_ticket(
            caller.project.id,
            ticket_id,
            actor=caller.actor,
            lock_project=True,
            latest_kind=_EVENT,
            edit=edit,
        )
    if result is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    ticket, events = result
    factory.ticket_events_written(ticket, events)
    return {"last_position": ticket.next_event_position - 1}
