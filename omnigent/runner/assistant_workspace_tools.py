"""Runner side of Otto's workspace tools: proxy each to its ``/v1/assistant/agent/`` route.

Each request carries the calling session as the orchestration source. The server checks that
session is the caller's Otto session bound to this runner, and refuses anything else.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

_TIMEOUT_SECONDS = 30.0

# Each tool: its method, its route, and the arguments the route takes.
_ROUTES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "assistant_overview": ("GET", "/v1/assistant/agent/overview", ()),
    "assistant_project_read": (
        "GET",
        "/v1/assistant/agent/project",
        ("project", "view", "ticket_id", "stage_id", "cursor", "limit"),
    ),
    "assistant_needs_you": ("GET", "/v1/assistant/agent/needs-you", ("limit",)),
    "assistant_flag": ("POST", "/v1/assistant/agent/flags", ("ref", "reason")),
    "assistant_unflag": ("POST", "/v1/assistant/agent/unflag", ("id", "outcome")),
    "assistant_set_notifications": (
        "PATCH",
        "/v1/assistant/agent/notifications",
        ("toasts", "sound", "desktop", "quiet_hours"),
    ),
    "tell_person": ("POST", "/v1/assistant/agent/tell", ("text", "refs", "suggestions")),
    "assistant_propose": (
        "POST",
        "/v1/assistant/agent/propose",
        ("kind", "title", "fields", "requested_by", "actions", "do"),
    ),
    "assistant_project_create": (
        "POST",
        "/v1/assistant/agent/projects",
        ("name", "requested_by"),
    ),
    "assistant_ticket_create": (
        "POST",
        "/v1/assistant/agent/tickets",
        ("project", "title", "description", "labels", "requested_by"),
    ),
    "assistant_role_session_open": (
        "POST",
        "/v1/assistant/agent/role-sessions",
        ("project", "identity_id", "requested_by"),
    ),
    "assistant_sessions_archive": (
        "POST",
        "/v1/assistant/agent/sessions/archive",
        ("session_ids", "requested_by"),
    ),
    "assistant_ticket_update": (
        "POST",
        "/v1/assistant/agent/tickets/update",
        (
            "project",
            "ticket_id",
            "title",
            "description",
            "stage_id",
            "add_labels",
            "remove_labels",
            "requested_by",
        ),
    ),
    "assistant_sign_off": (
        "POST",
        "/v1/assistant/agent/sign-offs",
        ("project", "ticket_id", "label", "value", "withdraw", "requested_by"),
    ),
    "assistant_answer_prompt": (
        "POST",
        "/v1/assistant/agent/prompts/answer",
        ("session_id", "elicitation_id", "answer", "requested_by"),
    ),
    "assistant_mandate_proposal": (
        "POST",
        "/v1/assistant/agent/mandate-proposals",
        ("project", "proposal_id", "accept", "requested_by"),
    ),
    "assistant_session_mode": (
        "POST",
        "/v1/assistant/agent/sessions/permission-mode",
        ("session_id", "mode", "requested_by"),
    ),
}
ASSISTANT_WORKSPACE_ROUTE_NAMES: frozenset[str] = frozenset(_ROUTES)


def _error(tool_name: str, response: httpx.Response) -> str:
    if response.status_code == 404:
        return json.dumps({"error": f"{tool_name}: Otto's tools are not available on this server"})
    try:
        detail: Any = response.json()
    except ValueError:
        detail = response.text[:1000]
    return json.dumps({"error": f"{tool_name} refused ({response.status_code})", "detail": detail})


async def execute_assistant_workspace_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """Run one of Otto's workspace tools through the server.

    :param tool_name: A name in :data:`ASSISTANT_WORKSPACE_ROUTE_NAMES`.
    :param arguments: JSON-encoded arguments from the model.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session.
    :returns: The server's JSON answer, or a JSON ``error``.
    """
    if server_client is None or conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session with server access"})
    try:
        args = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})
    method, path, keys = _ROUTES[tool_name]
    forwarded = {key: args[key] for key in keys if args.get(key) is not None}
    headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id}
    try:
        if method == "GET":
            response = await server_client.get(
                path, params=forwarded, headers=headers, timeout=_TIMEOUT_SECONDS
            )
        else:
            response = await server_client.request(
                method, path, json=forwarded, headers=headers, timeout=_TIMEOUT_SECONDS
            )
    except httpx.HTTPError:
        if tool_name == "tell_person":
            return json.dumps(
                {
                    "error": "The message could not be confirmed; do not resend it automatically",
                    "delivery": "unconfirmed",
                }
            )
        return json.dumps({"error": f"{tool_name}: the server did not answer; try again shortly"})
    if response.is_error:
        return _error(tool_name, response)
    return response.text
