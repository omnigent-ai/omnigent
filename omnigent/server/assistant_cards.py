"""The full payload behind Otto's ask-first approvals.

An ASK on one of Otto's write tools shows the person every argument the call will send. The
elicitation keeps its truncated ``content_preview`` and adds this card as an uncapped
``assistant_card`` extra. ``arguments`` is a copy of the exact argument object the call then runs
with, so the card can't show a different call from the one approved.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from omnigent.util.uuid import normalize_uuid

CARD_VERSION = 1
_BOARD_FACTORY = "factory"
_BOARD_TICKETS = "tickets"

# Each gated tool: its card action and its card heading.
ASSISTANT_CARD_TOOLS: dict[str, tuple[str, str]] = {
    "assistant_project_create": ("project_create", "Create project"),
    "assistant_ticket_create": ("ticket_create", "File ticket"),
    "assistant_ticket_update": ("ticket_update", "Edit ticket"),
    "assistant_role_session_open": ("role_session_open", "Open role session"),
    "assistant_sessions_archive": ("sessions_archive", "Archive sessions"),
    "assistant_sign_off": ("sign_off", "Give sign-off"),
    "assistant_answer_prompt": ("prompt_answer", "Answer approval prompt"),
    "assistant_mandate_proposal": ("mandate_proposal", "Decide mandate proposal"),
    "assistant_session_mode": ("session_mode", "Change permission mode"),
}

_FIELD_LABELS: dict[str, str] = {
    "name": "Name",
    "project": "Project",
    "title": "Title",
    "description": "Description",
    "labels": "Labels",
    "add_labels": "Add labels",
    "remove_labels": "Remove labels",
    "stage_id": "Stage",
    "ticket_id": "Ticket",
    "identity_id": "Role",
    "session_ids": "Sessions",
    "label": "Sign-off",
    "value": "Value",
    "withdraw": "Withdraw",
    "session_id": "Session",
    "elicitation_id": "Prompt",
    "answer": "Answer",
    "proposal_id": "Proposal",
    "accept": "Accept",
    "mode": "Mode",
    "requested_by": "Requested by",
}

_logger = logging.getLogger(__name__)


def assistant_card_extras(
    request: object, tool_name: object, arguments: object
) -> dict[str, Any] | None:
    """The elicitation extras carrying *tool_name*'s card, or ``None`` for any other tool.

    Display lookups read the app's stores when *request* is given; a failed lookup still leaves
    the id on the card. Run it off the event loop, since the lookups block.

    :param request: The request the call came in on, or ``None``.
    :param tool_name: The tool the call names, e.g. ``"assistant_ticket_create"``.
    :param arguments: The call's JSON arguments.
    :returns: ``{"assistant_card": card}``, or ``None`` when *tool_name* has no card.
    """
    if not isinstance(tool_name, str) or tool_name not in ASSISTANT_CARD_TOOLS:
        return None
    if not isinstance(arguments, dict):
        return None
    state = getattr(getattr(request, "app", None), "state", None)
    return {
        "assistant_card": build_assistant_card(
            tool_name,
            arguments,
            project_store=getattr(state, "project_store", None),
            conversation_store=getattr(state, "conversation_store", None),
            factory=getattr(state, "factory", None),
        )
    }


def build_assistant_card(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    project_store: Any,
    conversation_store: Any,
    factory: Any,
) -> dict[str, Any]:
    """The card for one gated call. Every argument becomes a field, in the order sent.

    :param tool_name: A key of :data:`ASSISTANT_CARD_TOOLS`.
    :param arguments: The call's arguments; copied into the card unchanged.
    :param project_store: Reads the project's name for the card, or ``None``.
    :param conversation_store: Reads each archived session's title, or ``None``.
    :param factory: Tells the project's board apart, or ``None`` on the feature board.
    :returns: The card, as the Product Designer's ``assistant_card`` contract describes it.
    """
    action, title = ASSISTANT_CARD_TOOLS[tool_name]
    items = _archive_items(arguments, conversation_store) if action == "sessions_archive" else []
    requested_by = arguments.get("requested_by")
    return {
        "version": CARD_VERSION,
        "tool": tool_name,
        "action": action,
        "title": title,
        "project": _project_card(arguments, project_store, factory),
        "fields": [
            {"key": key, "label": _FIELD_LABELS.get(key, key), "value": _field_value(value)}
            for key, value in arguments.items()
        ],
        "items": items,
        "requested_by": requested_by if isinstance(requested_by, str) else None,
        "arguments": copy.deepcopy(arguments),
    }


def _field_value(value: Any) -> str | list[str]:
    if isinstance(value, list):
        return [_text(item) for item in value]
    return _text(value)


def _text(value: Any) -> str:
    if isinstance(value, dict):
        label = value.get("key")
        assigned = value.get("value")
        if assigned in (None, ""):
            return str(label)
        return f"{label}: {assigned}"
    return "" if value is None else str(value)


def _project_card(
    arguments: dict[str, Any], project_store: Any, factory: Any
) -> dict[str, Any] | None:
    reference = arguments.get("project")
    if not isinstance(reference, str):
        return None
    project = _lookup_project(reference, project_store)
    board = None
    if project is not None:
        board = _board_of(project, factory)
    return {
        "id": project.id if project is not None else reference,
        "name": project.name if project is not None else None,
        "board": board,
    }


def _lookup_project(reference: str, project_store: Any) -> Any:
    key = normalize_uuid(reference.strip())
    if project_store is None or not key:
        return None
    try:
        return project_store.get_for_access([key]).get(key)
    except Exception:
        _logger.warning("assistant card could not read a project", exc_info=True)
        return None


def _board_of(project: Any, factory: Any) -> str | None:
    if factory is None:
        return _BOARD_TICKETS
    try:
        from omnigent.server.needs_you import factory_running_ids

        running = factory_running_ids({project.id: project}, factory)
    except Exception:
        _logger.warning("assistant card could not read a project's board", exc_info=True)
        return None
    return _BOARD_FACTORY if project.id in running else _BOARD_TICKETS


def _archive_items(arguments: dict[str, Any], conversation_store: Any) -> list[dict[str, str]]:
    session_ids = arguments.get("session_ids")
    if not isinstance(session_ids, list):
        return []
    return [
        {"id": session_id, "title": _session_title(session_id, conversation_store)}
        for session_id in session_ids
        if isinstance(session_id, str)
    ]


def _session_title(session_id: str, conversation_store: Any) -> str:
    if conversation_store is None:
        return session_id
    try:
        conversation = conversation_store.get_conversation(session_id)
    except Exception:
        _logger.warning("assistant card could not read a session title", exc_info=True)
        return session_id
    title = getattr(conversation, "title", None) if conversation is not None else None
    return title if isinstance(title, str) and title else session_id
