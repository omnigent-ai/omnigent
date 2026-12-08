"""The person's own decisions their Otto makes for them: sign-offs, approval prompts, mandates.

The agent routes verify the caller is the owner's current Otto session before any of these run.
Each one checks what the person could do in person and records the action as Otto's, for them.
No other agent reaches these: Leads, roles and other sessions stay refused on the person's routes.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.requests import Request

from omnigent.entities.project import Project
from omnigent.entities.project_ticket import TicketActor, TicketLabel, UpdateTicket
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import tickets as factory_tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.signoffs import GATE_LABELS, OWNER_OK_LABEL
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import pending_elicitations
from omnigent.server.assistant_messages import REQUESTED_BY_MAX_CHARS
from omnigent.server.assistant_write_limits import ID_MAX_CHARS, LABEL_VALUE_MAX_CHARS
from omnigent.server.assistant_writes import (
    owned_project,
    refuse_unowned_sessions,
    runs_factory,
    writable_project,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.needs_you import has_question_form
from omnigent.server.product_approval import refuse_sign_offs_not_theirs
from omnigent.server.routes._sessions.helpers import (
    _ancestor_session_ids,
    _apply_pending_policy_ask_writes,
    _session_owns_pending_elicitation,
    announce_projects_changed,
)
from omnigent.server.routes._sessions.orchestration import _resolve_elicitation
from omnigent.server.stale_runner_refresh import TextChange, recycle_stale_sessions_soon
from omnigent.stores import AgentStore, ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.telemetry.surface import ASSISTANT_SIGN_OFF_CLIENT, SignOffClient
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

#: Who the record of an approval prompt Otto answered names.
ANSWERED_BY_ASSISTANT = "assistant"
_OTTO_SIGN_OFF_CLIENT = SignOffClient(ASSISTANT_SIGN_OFF_CLIENT, "otto")


class AssistantSignOff(BaseModel):
    """The arguments of ``assistant_sign_off``: give or withdraw one sign-off on one ticket."""

    model_config = ConfigDict(extra="forbid")

    project: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    ticket_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    label: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    value: str | None = Field(default=None, max_length=LABEL_VALUE_MAX_CHARS)
    withdraw: bool = False
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)

    @field_validator("label")
    @classmethod
    def gate_label(cls, label: str) -> str:
        """Only the person's sign-offs; ``approved`` stays the Reviewer's."""
        if label not in GATE_LABELS:
            raise ValueError(f"label must be one of {', '.join(GATE_LABELS)}")
        return label

    @model_validator(mode="after")
    def check_value(self) -> AssistantSignOff:
        """A withdrawal takes no value; ``owner-ok`` names the full commit it accepts."""
        if self.withdraw and self.value is not None:
            raise ValueError("A withdrawal takes no value")
        if not self.withdraw and self.label == OWNER_OK_LABEL and not (self.value or "").strip():
            raise ValueError(f"{OWNER_OK_LABEL} needs the full commit SHA as its value")
        return self


async def sign_off_for_owner(
    request: Request,
    user_id: str | None,
    owner: str,
    source_session_id: str,
    body: AssistantSignOff,
    *,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    auth_provider: AuthProvider | None,
) -> dict[str, Any]:
    """Give or withdraw *body*'s sign-off as the person would, recorded as their Otto's.

    The person's own rules apply: on a Factory board, Factory's at the person's level there; on a
    feature board, the product-approver, ``risk-ok`` and owner rules. A read-only share refuses.

    :raises OmnigentError: ``NOT_FOUND``, or ``FORBIDDEN`` when the person couldn't do it either.
    """
    factory = getattr(request.app.state, "factory", None)
    project, level = await asyncio.to_thread(
        writable_project,
        project_store,
        body.project,
        user_id=user_id,
        owner=owner,
        auth_provider=auth_provider,
        factory=factory,
    )
    add = [] if body.withdraw else [{"key": body.label, "value": (body.value or "").strip()}]
    remove = [body.label] if body.withdraw else []
    if factory is not None and runs_factory(project, factory):
        caller = FactoryCaller(user_id, project, level, source_session_id, assistant=True)
        ticket = await asyncio.to_thread(
            factory_tickets.update_ticket,
            factory,
            caller,
            body.ticket_id,
            add_labels=[{key: value for key, value in label.items() if value} for label in add],
            remove_labels=remove,
        )
        board = "factory"
    else:
        refuse_sign_offs_not_theirs(project, user_id, [body.label])
        changes = UpdateTicket(
            add_labels=[
                TicketLabel(key=label["key"], value=label["value"] or None) for label in add
            ]
            or None,
            remove_labels=remove or None,
        )
        actor = TicketActor(
            user_id=user_id,
            session_id=source_session_id,
            client=_OTTO_SIGN_OFF_CLIENT,
            assistant=True,
        )
        ticket = await asyncio.to_thread(
            ticket_store.update, project.id, body.ticket_id, changes, actor
        )
        board = "tickets"
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if notifications is not None:
            notifications.wake()
    return {
        "object": "assistant.sign_off",
        "id": ticket["id"],
        "project_id": project.id,
        "board": board,
        "label": body.label,
        "withdrawn": body.withdraw,
    }


class AssistantPromptAnswer(BaseModel):
    """The arguments of ``assistant_answer_prompt``: approve or decline one approval prompt."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    elicitation_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    answer: Literal["accept", "decline"]
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)


async def answer_prompt_for_owner(
    user_id: str | None,
    source_session_id: str,
    body: AssistantPromptAnswer,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None,
) -> dict[str, Any]:
    """Answer an approval prompt in another session the owner owns, as the person's answer does.

    Otto never answers its own prompts, its sub-agents' or a question for the person. The answer is
    only approve or decline, never a rule to remember, and the resolved event names Otto.

    :raises OmnigentError: ``FORBIDDEN`` for Otto's own lineage or a question, ``NOT_FOUND`` for a
        session the owner doesn't own or a prompt that isn't pending there.
    """
    session_id = normalize_uuid(body.session_id.strip())
    source = normalize_uuid(source_session_id)
    if not session_id:
        raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
    lineage = await asyncio.to_thread(_ancestor_session_ids, conversation_store, session_id)
    if session_id == source or source in lineage:
        raise OmnigentError(
            "Otto can't answer its own approval prompts or its sub-agents'",
            code=ErrorCode.FORBIDDEN,
        )
    await asyncio.to_thread(
        refuse_unowned_sessions,
        [session_id],
        user_id=user_id,
        conversation_store=conversation_store,
        permission_store=permission_store,
    )
    elicitation_id = body.elicitation_id.strip()
    pending = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
    if pending is None or not _session_owns_pending_elicitation(session_id, elicitation_id):
        raise OmnigentError("No such approval prompt is pending there", code=ErrorCode.NOT_FOUND)
    params = pending[1].get("params")
    if has_question_form(params if isinstance(params, dict) else {}):
        raise OmnigentError(
            "That's a question for the person; Otto answers approval prompts only",
            code=ErrorCode.FORBIDDEN,
        )
    conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conversation is None:
        raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
    data = {"elicitation_id": elicitation_id, "action": body.answer}
    await _resolve_elicitation(
        session_id,
        data,
        runner_router,
        conversation_store,
        answered_by=ANSWERED_BY_ASSISTANT,
    )
    await _apply_pending_policy_ask_writes(
        session_id, conversation, conversation_store, agent_store, data
    )
    _logger.info(
        "Otto session %s answered approval prompt %s in session %s for its owner: %s",
        source,
        elicitation_id,
        session_id,
        body.answer,
    )
    return {
        "object": "assistant.prompt_answer",
        "session_id": session_id,
        "elicitation_id": elicitation_id,
        "answer": body.answer,
        "answered_by": ANSWERED_BY_ASSISTANT,
    }


class AssistantMandateProposal(BaseModel):
    """The arguments of ``assistant_mandate_proposal``: accept or dismiss one pending proposal."""

    model_config = ConfigDict(extra="forbid")

    project: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    proposal_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    accept: bool
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)


async def resolve_mandate_proposal_for_owner(
    request: Request,
    user_id: str | None,
    owner: str,
    body: AssistantMandateProposal,
    *,
    project_store: ProjectStore,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None,
) -> dict[str, Any]:
    """Accept or dismiss a mandate proposal in a project the owner owns, as the owner can.

    Accepting refreshes the project's sessions as the person's own accept does.

    :raises OmnigentError: ``NOT_FOUND`` for a project or proposal, ``FORBIDDEN`` for a project
        shared with the owner, ``CONFLICT`` for a stale replacement.
    """
    project: Project = await asyncio.to_thread(
        owned_project,
        project_store,
        body.project,
        user_id=user_id,
        owner=owner,
        auth_provider=auth_provider,
    )
    proposal_id = normalize_uuid(body.proposal_id.strip()) or body.proposal_id.strip()
    updated = await asyncio.to_thread(
        project_store.resolve_mandate_proposal,
        project.id,
        proposal_id,
        user_id=user_id,
        accept=body.accept,
    )
    if updated is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    if body.accept:
        recycle_stale_sessions_soon(
            request.app, updated, TextChange(), conversations=conversation_store, template=request
        )
    announce_projects_changed(user_id)
    return {
        "object": "assistant.mandate_proposal",
        "project_id": updated.id,
        "proposal_id": proposal_id,
        "accepted": body.accept,
    }
