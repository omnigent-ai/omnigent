"""Refuse coordination writes from a side chat of a project role, decided from server state.

A side chat forked from the project's Lead session, or from an identity's active
session, keeps the role's persona but not its authority: the main session holds
the role. The runner refuses those tool calls too; this is the server's check,
so a runner that skips its own guard still can't coordinate.

The exception is a scheduled run of an automation bound to that role: the scheduler
starts each run in a fresh side chat of the role's session, and while it runs it acts
as the role, so it can file tickets, move stages and message the Lead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request

from omnigent.entities import Conversation
from omnigent.entities.project import PROJECT_IDENTITY_LABEL_KEY, Project
from omnigent.entities.project_routing import LEAD_IDENTITY_ID, LEAD_NAME
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.slack_responder import (
    SlackResponder,
    calling_responder_lineage,
    refuse_slack_responder,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.project_store import ProjectStore
from omnigent.util.uuid import normalize_uuid


@dataclass(frozen=True)
class RoleSideChat:
    """Where a role side chat sits: the role's session and the project's Lead session."""

    role_session_id: str
    role_name: str
    lead_session_id: str | None


def side_chat_source_id(conversation: Conversation) -> str | None:
    """The session a side chat was forked from, from server-owned metadata, or ``None``."""
    source = conversation.side_chat_parent_id or (conversation.labels or {}).get(
        SIDE_CHAT_SOURCE_LABEL_KEY
    )
    return normalize_uuid(source) if source else None


def project_role_of_session(
    project: Project,
    session_id: str,
    conversations: ConversationStore,
    projects: ProjectStore,
    *,
    include_instructions: bool = False,
) -> dict[str, str] | None:
    """The role *session_id* holds in *project*: the Lead, an identity, or ``None``.

    An identity's session holds the role only while it is that identity's active session.
    """
    if project.main_session_id and normalize_uuid(project.main_session_id) == session_id:
        role = {"id": LEAD_IDENTITY_ID, "name": LEAD_NAME}
        if include_instructions and project.lead_charter:
            role["instructions"] = project.lead_charter
        return role
    session = conversations.get_conversation(session_id)
    identity_id = (session.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY) if session else None
    if session is None or session.project_id != project.id or not identity_id:
        return None
    identity = projects.get_identity(project.id, identity_id, user_id=project.user_id)
    if identity is None or identity.active_session_id != session.id:
        return None
    role = {"id": identity.id, "name": identity.name}
    if include_instructions and identity.instructions:
        role["instructions"] = identity.instructions
    return role


# How far up a caller's parents and side-chat sources the check looks for a role.
_MAX_LINEAGE_DEPTH = 32

# A run is in progress from dispatch until it finishes; it records its session only once running.
_RUN_IN_PROGRESS = frozenset({"starting", "running"})


def scheduled_task_store_of(request: Request) -> Any | None:
    """The app's scheduled-task store, or ``None`` on a server without one."""
    app = request.scope.get("app")
    return getattr(getattr(app, "state", None), "scheduled_task_store", None)


def role_run_holds_role(conversation: Conversation, role_id: str, scheduled_tasks: Any) -> bool:
    """Whether *conversation* is an in-progress run of an automation bound to *role_id*.

    The run label is server-owned, forks drop it and a person writing in the chat clears
    it, so an ad-hoc side chat, or a run that has finished, never holds the role.
    """
    run_id = (conversation.labels or {}).get(SCHEDULED_TASK_RUN_LABEL_KEY)
    if not run_id or scheduled_tasks is None:
        return False
    run = scheduled_tasks.get_run(run_id)
    if run is None or run.status not in _RUN_IN_PROGRESS:
        return False
    if run.conversation_id is not None and not _same_id(run.conversation_id, conversation.id):
        return False
    task = scheduled_tasks.get(run.scheduled_task_id)
    bound = task.project_identity_id if task is not None else None
    return bound is not None and _same_id(bound, role_id)


def _same_id(left: str, right: str) -> bool:
    return (normalize_uuid(left) or left) == (normalize_uuid(right) or right)


def role_side_chat_of(
    request: Request,
    *,
    user_id: str | None,
    conversations: ConversationStore,
    projects: ProjectStore,
) -> RoleSideChat | None:
    """Where the caller sits when it runs under a role's side chat, else ``None``.

    The caller is the session named by the orchestration-source header; requests
    without it (people using the UI or API) never are. The walk follows
    sub-agent parents and side-chat sources, so a sub-agent of a role's side chat,
    or a side chat of one, is held to the same limit. Lineages deeper than the
    bound are refused, as for archive. A scheduled run of the role's own automation,
    and its sub-agents, hold the role while it runs; a side chat opened from the run
    does not.
    """
    raw_source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    current_id = normalize_uuid(raw_source) if raw_source else None
    seen: set[str] = set()
    # Only the run itself and its sub-agents act for it; a side chat opened from it doesn't.
    via_side_chat = False
    while current_id is not None:
        if current_id in seen or len(seen) >= _MAX_LINEAGE_DEPTH:
            return RoleSideChat(current_id, "role", None)
        seen.add(current_id)
        current = conversations.get_conversation(current_id)
        if current is None:
            return None
        source_id = side_chat_source_id(current)
        if source_id is not None:
            source = conversations.get_conversation(source_id)
            project = (
                projects.get(source.project_id, user_id=user_id)
                if source is not None and source.project_id
                else None
            )
            role = (
                project_role_of_session(project, source_id, conversations, projects)
                if project is not None
                else None
            )
            if role is not None and project is not None:
                if not via_side_chat and role_run_holds_role(
                    current, role["id"], scheduled_task_store_of(request)
                ):
                    return None
                lead = normalize_uuid(project.main_session_id) if project.main_session_id else None
                return RoleSideChat(source_id, role["name"], lead)
            current_id = source_id
            via_side_chat = True
            continue
        parent = current.parent_conversation_id
        current_id = normalize_uuid(parent) if parent else None
    return None


def refuse_role_side_chat(
    request: Request,
    *,
    action: str,
    user_id: str | None,
    conversations: ConversationStore,
    projects: ProjectStore | None,
) -> None:
    """Raise 403 when a side chat of a project role attempts a coordination write.

    :param action: What was attempted, for the message, e.g. ``"Creating tickets"``.
    :raises OmnigentError: ``FORBIDDEN`` naming the main session to ask instead.
    """
    if projects is None or ORCHESTRATION_SOURCE_HEADER not in request.headers:
        return
    refuse_slack_responder(request, conversations, action)
    found = role_side_chat_of(
        request, user_id=user_id, conversations=conversations, projects=projects
    )
    if found is None:
        return
    raise OmnigentError(
        f"{action} is refused in a side chat of the project's {found.role_name}. The main "
        f"session holds the role: message it (session {found.role_session_id}) or comment "
        "on the ticket.",
        code=ErrorCode.FORBIDDEN,
    )


def refuse_role_side_chat_message(
    request: Request,
    target_id: str,
    *,
    user_id: str | None,
    conversations: ConversationStore,
    projects: ProjectStore | None,
) -> None:
    """Let a role side chat message only its role's session or the project's Lead.

    :param target_id: The resolved session the message is for.
    :raises OmnigentError: ``FORBIDDEN`` for any other target.
    """
    if projects is None or ORCHESTRATION_SOURCE_HEADER not in request.headers:
        return
    target = normalize_uuid(target_id)
    responder = calling_responder_lineage(request, conversations)
    if responder is not None:
        if target not in _responder_leads(responder, conversations, projects, user_id):
            raise OmnigentError(
                "A Slack thread's responder may message only the project's Lead.",
                code=ErrorCode.FORBIDDEN,
            )
        return
    found = role_side_chat_of(
        request, user_id=user_id, conversations=conversations, projects=projects
    )
    if found is None or target in {found.role_session_id, found.lead_session_id}:
        return
    raise OmnigentError(
        f"A side chat of the project's {found.role_name} may message only its main session "
        f"(session {found.role_session_id}) or the Lead.",
        code=ErrorCode.FORBIDDEN,
    )


def _responder_leads(
    responder: SlackResponder,
    conversations: ConversationStore,
    projects: ProjectStore,
    user_id: str | None,
) -> set[str]:
    """The Lead session a responder may message: its project's main session."""
    session = conversations.get_conversation(responder.session_id)
    project = (
        projects.get(session.project_id, user_id=user_id)
        if session is not None and session.project_id
        else None
    )
    if project is None or not project.main_session_id:
        return set()
    return {normalize_uuid(project.main_session_id)}
