"""Adapt peer messages to the existing session event API."""

import json
import re
from typing import Any

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.session_host import normalize_session_id
from omnigent.tools.builtins.session_message import (
    SESSION_MESSAGE_MAX_CHARS,
    peer_session_messaging_enabled,
)

# Names the server resolves to the sender's project router.
_ROUTER_ALIASES = frozenset({"lead", "orchestrator"})


async def execute_message_tool(
    args: dict[str, Any], client: httpx.AsyncClient | None, source_id: str | None
) -> str:
    raw_target = args.get("session_id")
    try:
        alias = raw_target.strip().lower() if isinstance(raw_target, str) else None
        target = alias if alias in _ROUTER_ALIASES else normalize_session_id(raw_target)
    except ValueError:
        return json.dumps(
            {"error": "Provide a valid session_id (UUID, numeric managed ID or `lead`)"}
        )
    message = args.get("message")
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > SESSION_MESSAGE_MAX_CHARS
    ):
        return json.dumps(
            {"error": f"Provide a non-blank message of 1–{SESSION_MESSAGE_MAX_CHARS} characters"}
        )
    if client is None or source_id is None:
        return json.dumps({"error": "Session messaging requires an authenticated runner"})
    if not peer_session_messaging_enabled():
        return json.dumps({"error": "Messaging other sessions is disabled on this runner"})
    try:
        path = f"/v1/sessions/{target}/events"
        payload = {"type": "session_message", "data": {"message": message}}
        headers = {ORCHESTRATION_SOURCE_HEADER: source_id}
        response = await client.post(path, headers=headers, json=payload, timeout=60)
        if response.status_code >= 500 or response.status_code in (408, 429):
            raise httpx.HTTPError("Delivery acknowledgement unavailable")
    except (httpx.HTTPError, ValueError):
        return json.dumps(
            {"error": "Delivery could not be confirmed; do not automatically resend"}
        )
    if response.is_error:
        return json.dumps({"error": "Session message refused", "detail": response.text[:1000]})
    try:
        acknowledgement = response.json()
        if not isinstance(acknowledgement, dict) or not isinstance(
            acknowledgement.get("queued"), bool
        ):
            raise ValueError("Expected a delivery acknowledgement with boolean queued")
        if acknowledgement.get("denied") is True:
            acknowledgement["error"] = (
                f"Session message denied by policy: {acknowledgement.get('reason', 'Denied')}"
            )
        return json.dumps(acknowledgement)
    except ValueError:
        return json.dumps(
            {"error": "Delivery could not be confirmed; do not automatically resend"}
        )


_PENDING_ID_RE = re.compile(r"pending_[0-9a-f]{32}")


async def execute_message_status_tool(
    args: dict[str, Any], client: httpx.AsyncClient | None
) -> str:
    """Read what became of a message this session sent another session."""
    try:
        target = normalize_session_id(args.get("session_id"))
    except ValueError:
        return json.dumps({"error": "Provide the session_id the message was sent to (not `lead`)"})
    pending_id = args.get("pending_id")
    if not isinstance(pending_id, str) or not _PENDING_ID_RE.fullmatch(pending_id):
        return json.dumps({"error": "Provide the pending_id sys_session_message returned"})
    if client is None:
        return json.dumps({"error": "Checking a message requires an authenticated runner"})
    try:
        response = await client.get(
            f"/v1/sessions/{target}/pending-inputs/{pending_id}", timeout=30
        )
    except httpx.HTTPError:
        return json.dumps({"error": "The server did not answer; try again shortly"})
    if response.is_error:
        return json.dumps(
            {"error": "Could not read the message's status", "detail": response.text[:1000]}
        )
    return response.text
