"""Refresh-only route: save a session's project instructions without launching anything.

The server sends ``POST /v1/sessions/{session_id}/instructions`` with
``{"session_instructions": text}`` to runners that advertise the project-instruction
refresh capability. The request stops here, so no process or terminal launch can
follow it. A session's launch reads the saved text at its next launch.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote

from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.runner.session_instructions import remember_session_instructions

_PATH = re.compile(r"^/v1/sessions/([^/]+)/instructions$")


async def _read_body(receive: Receive) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            return b"".join(chunks)


async def _respond(send: Send, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def refresh_only(app: ASGIApp) -> ASGIApp:
    """Wrap *app* so the refresh-only route answers before the runner's routes see a request."""

    async def asgi(scope: Scope, receive: Receive, send: Send) -> None:
        match = (
            _PATH.match(scope.get("path", ""))
            if scope["type"] == "http" and scope.get("method") == "POST"
            else None
        )
        if match is None:
            await app(scope, receive, send)
            return
        session_id = unquote(match[1])
        try:
            body: Any = json.loads(await _read_body(receive) or b"{}")
        except ValueError:
            body = None
        text = body.get("session_instructions") if isinstance(body, dict) else None
        if not isinstance(body, dict) or not isinstance(text, str):
            await _respond(send, 400, {"error": "invalid_request"})
            return
        update_text = body.get("session_update_instructions")
        remember_session_instructions(
            session_id, text, update_text if isinstance(update_text, str) else None
        )
        await _respond(send, 200, {"session_id": session_id, "saved": True})

    return asgi
