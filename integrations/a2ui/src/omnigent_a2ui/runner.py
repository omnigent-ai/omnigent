"""Runner side of the ``sys_a2ui_*`` tools: proxies to the session's ``/a2ui`` routes."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import httpx
from pydantic import ValidationError

from omnigent_a2ui.tools import (
    A2UI_TOOL_NAMES,
    A2uiDeleteArguments,
    A2uiRenderArguments,
)

__all__ = ["A2UI_TOOL_NAMES", "execute_a2ui_tool"]

_TIMEOUT = httpx.Timeout(60.0, connect=30.0)
_NOT_ENABLED = "A2UI surfaces are not enabled on this Omnigent server"


def _error(code: str, message: str) -> str:
    return json.dumps({"error": {"code": code, "message": message}})


def _parse(model: type[A2uiRenderArguments] | type[A2uiDeleteArguments], arguments: str) -> Any:
    try:
        return model.model_validate(json.loads(arguments or "{}"))
    except (ValueError, ValidationError) as exc:
        raise _InvalidArguments(str(exc)) from exc


class _InvalidArguments(Exception):
    pass


async def execute_a2ui_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    call_id: str | None,
    invocation_id: str | None,
    agent_name: str | None,
) -> str:
    """Run one ``sys_a2ui_*`` call against the server and return the tool output.

    :param tool_name: ``"sys_a2ui_render"`` or ``"sys_a2ui_delete"``.
    :param arguments: The call's JSON arguments.
    :param call_id: The tool call id. With ``invocation_id`` it derives the
        ``op_id``, ``sha256(invocation_id:call_id)``, so a retried call returns
        its original result.
    :param invocation_id: The rendering invocation, recorded on the surface.
    :param agent_name: The producing agent's name, shown as the surface's producer.
    :returns: ``{"status": "rendered", "surfaces": [...]}``,
        ``{"status": "closed", ...}`` or ``{"error": {"code", "message", ...}}``.
    """
    if server_client is None or not conversation_id:
        return _error("UNAVAILABLE", f"{tool_name} requires server access and a session id")
    # Call ids alone can repeat: some harnesses derive them from the call's content.
    op_id = (
        hashlib.sha256(f"{invocation_id or ''}:{call_id}".encode()).hexdigest()
        if call_id
        else uuid.uuid4().hex
    )
    base = f"/v1/sessions/{conversation_id}/a2ui"
    try:
        if tool_name == "sys_a2ui_render":
            render = _parse(A2uiRenderArguments, arguments)
            path = f"{base}/render"
            body: dict[str, Any] = {
                "op_id": op_id,
                "messages": render.messages,
                "owner_invocation_id": invocation_id,
                "wait": render.wait,
                "producer": {"kind": "tool", "name": agent_name or "agent"},
            }
        else:
            delete = _parse(A2uiDeleteArguments, arguments)
            path = f"{base}/surfaces/close"
            body = {"surface_id": delete.surface_id, "op_id": op_id}
    except _InvalidArguments as exc:
        return _error("VALIDATION_FAILED", f"invalid {tool_name} arguments: {exc}")
    try:
        response = await server_client.post(path, json=body, timeout=_TIMEOUT)
    except ValueError as exc:  # NaN or an infinity, which JSON can't carry
        return _error("VALIDATION_FAILED", f"invalid {tool_name} arguments: {exc}")
    except httpx.HTTPError as exc:
        return _error("UNAVAILABLE", f"{tool_name} could not reach the server: {exc}")
    return _result(tool_name, body, response)


def _result(tool_name: str, body: dict[str, Any], response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if (
        response.status_code in (413, 422)
        and isinstance(payload, dict)
        and isinstance(payload.get("error"), dict)
    ):
        return json.dumps({"error": payload["error"]})
    if response.status_code == 404:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        reason = detail if isinstance(detail, str) and detail != "Not Found" else _NOT_ENABLED
        return _error("UNAVAILABLE", reason)
    if response.status_code != 200 or not isinstance(payload, dict):
        return _error("UNAVAILABLE", f"{tool_name} failed with HTTP {response.status_code}")
    if tool_name == "sys_a2ui_render":
        return json.dumps({"status": "rendered", "surfaces": payload.get("surfaces", [])})
    return json.dumps({"status": "closed", "surface_id": body["surface_id"], **payload})
