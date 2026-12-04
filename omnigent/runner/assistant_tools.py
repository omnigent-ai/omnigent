"""Runner side of Otto's mailbox tools: proxy them to the server's ``/v1/assistant`` routes.

Both carry the session as the orchestration source; the server checks it is the
caller's assistant session bound to this runner.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

_SEND_FIELDS = ("to", "text", "expects_reply", "reply_within_seconds", "reply_to")


def _error(tool_name: str, response: httpx.Response) -> str:
    if response.status_code == 404:
        return json.dumps({"error": f"{tool_name}: this server has no assistant mailbox"})
    try:
        detail: Any = response.json()
    except ValueError:
        detail = response.text[:1000]
    return json.dumps({"error": f"{tool_name} refused ({response.status_code})", "detail": detail})


async def execute_assistant_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """Run ``assistant_mail`` or ``assistant_send`` through the server.

    :param tool_name: ``"assistant_mail"`` or ``"assistant_send"``.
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
    headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id}
    try:
        if tool_name == "assistant_mail":
            params = {key: args[key] for key in ("since", "limit") if args.get(key) is not None}
            response = await server_client.get(
                "/v1/assistant/mail", params=params, headers=headers, timeout=30.0
            )
        else:
            body = {key: args[key] for key in _SEND_FIELDS if args.get(key) is not None}
            response = await server_client.post(
                "/v1/assistant/send", json=body, headers=headers, timeout=60.0
            )
    except httpx.HTTPError:
        if tool_name == "assistant_send":
            return json.dumps(
                {
                    "error": "Delivery could not be confirmed; do not automatically resend",
                    "delivery": "unconfirmed",
                }
            )
        return json.dumps({"error": "The server did not answer; try again shortly"})
    if response.is_error:
        return _error(tool_name, response)
    return response.text
