# Guards the refresh-only route: saving project text on a runner never reaches a launch path.
"""A refresh request for a session with a closed terminal saves its text and launches nothing."""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.runner import session_instructions
from omnigent.runner.transports.ws_tunnel.frames import (
    RequestFrame,
    ResponseHeadFrame,
    decode_frame,
    encode_body,
)
from omnigent.runner.transports.ws_tunnel.serve import dispatch_via_asgi


@pytest.fixture(autouse=True)
def _private_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_instructions, "_latest", {})
    monkeypatch.setattr(session_instructions, "_latest_update", {})


class _Downstream:
    """Stands for the runner's routes: every request that reaches it could launch something."""

    def __init__(self) -> None:
        self.paths: list[str] = []

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.paths.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


async def _dispatch(app: Any, method: str, path: str, payload: dict[str, Any]) -> list[Any]:
    body, encoding = encode_body(json.dumps(payload).encode(), "application/json")
    frame = RequestFrame(
        id="req-1",
        method=method,
        path=path,
        headers=[["content-type", "application/json"]],
        body=body,
        encoding=encoding,
    )
    sent: list[Any] = []

    async def send_text(text: str) -> None:
        sent.append(decode_frame(text))

    await dispatch_via_asgi(app, frame, send_text)
    return sent


@pytest.mark.asyncio
async def test_a_refresh_saves_the_text_for_a_session_whose_terminal_was_closed() -> None:
    session_instructions.remember_session_instructions("sess-1", "Ship weekly.")
    downstream = _Downstream()

    sent = await _dispatch(
        downstream,
        "POST",
        "/v1/sessions/sess-1/instructions",
        {"session_instructions": "Ship daily."},
    )

    [head] = [frame for frame in sent if isinstance(frame, ResponseHeadFrame)]
    assert head.status == 200
    assert downstream.paths == []
    assert session_instructions.latest_session_instructions("sess-1") == "Ship daily."


@pytest.mark.asyncio
async def test_other_requests_still_reach_the_runner_routes() -> None:
    """Control: the same dispatch forwards a request the refresh route does not own."""
    downstream = _Downstream()

    await _dispatch(downstream, "POST", "/v1/sessions/sess-1/events", {"content": "hi"})

    assert downstream.paths == ["/v1/sessions/sess-1/events"]


@pytest.mark.asyncio
async def test_a_refresh_without_text_is_refused_and_saves_nothing() -> None:
    session_instructions.remember_session_instructions("sess-1", "Ship weekly.")
    downstream = _Downstream()

    sent = await _dispatch(downstream, "POST", "/v1/sessions/sess-1/instructions", {"text": "x"})

    [head] = [frame for frame in sent if isinstance(frame, ResponseHeadFrame)]
    assert head.status == 400
    assert downstream.paths == []
    assert session_instructions.latest_session_instructions("sess-1") == "Ship weekly."
