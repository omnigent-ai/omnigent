"""A single-user server refuses requests from the desktop's agent browser views."""

from __future__ import annotations

import inspect

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from omnigent.server import app as server_app

_MARKER = {"X-Omnigent-Agent-Browser": "1"}


async def _ok(_request) -> PlainTextResponse:
    return PlainTextResponse("served")


async def _echo(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_text("served")
    await websocket.close()


def _client(*, without_auth_provider: bool) -> TestClient:
    inner = Starlette(
        routes=[
            Route("/v1/sessions", _ok, methods=["GET", "POST"]),
            WebSocketRoute("/ws", _echo),
        ]
    )
    inner.add_middleware(
        server_app._RejectAgentBrowserMiddleware,
        without_auth_provider=without_auth_provider,
    )
    return TestClient(inner)


@pytest.fixture(autouse=True)
def _multi_user_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_server_without_an_auth_provider_refuses_marked_requests(method: str) -> None:
    client = _client(without_auth_provider=True)
    refused = client.request(method, "/v1/sessions", headers=_MARKER)
    assert refused.status_code == 403
    assert client.request(method, "/v1/sessions").text == "served"


def test_the_marker_matches_in_any_case() -> None:
    client = _client(without_auth_provider=True)
    assert client.get("/v1/sessions", headers={"x-omnigent-agent-browser": "0"}).status_code == 403


def test_the_single_user_local_runtime_refuses_marked_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    client = _client(without_auth_provider=False)
    assert client.get("/v1/sessions", headers=_MARKER).status_code == 403
    assert client.get("/v1/sessions").text == "served"


def test_a_multi_user_server_serves_marked_requests() -> None:
    client = _client(without_auth_provider=False)
    assert client.get("/v1/sessions", headers=_MARKER).text == "served"


def test_a_marked_websocket_handshake_is_closed_before_any_route() -> None:
    client = _client(without_auth_provider=True)
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/ws", headers=_MARKER) as websocket:
            websocket.receive_text()
    assert closed.value.code == 1008
    with client.websocket_connect("/ws") as websocket:
        assert websocket.receive_text() == "served"


def test_create_app_installs_the_refusal_outermost() -> None:
    # The app factory needs stores and a runtime; checking its wiring keeps this test hermetic.
    source = inspect.getsource(server_app.create_app)
    tail = source[source.index("_RejectInternalPathsMiddleware, base_path") :]
    assert "_RejectAgentBrowserMiddleware, without_auth_provider=auth_provider is None" in tail
    assert "add_middleware" not in tail.split("_RejectAgentBrowserMiddleware", 1)[1]
