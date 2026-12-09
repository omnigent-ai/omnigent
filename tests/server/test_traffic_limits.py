"""Unit tests for per-connection WebSocket message limits."""

from __future__ import annotations

import json
from types import MappingProxyType

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

import omnigent.server.traffic_limits as traffic_limits
from omnigent.server.traffic_limits import (
    NO_WEBSOCKET_LIMITS,
    WS_CLOSE_MESSAGE_TOO_BIG,
    WS_CLOSE_TRY_AGAIN_LATER,
    WebSocketLimits,
    WebSocketMessageLimit,
    WebSocketMessageLimitsMiddleware,
    websocket_endpoint_name,
    websocket_limits_from_config,
)


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("/v1/sessions/updates", "sessions_updates"),
        ("/v1/sessions/s1/resources/terminals/t1/attach", "terminal_attach"),
        ("/v1/sessions/s1/resources/chrome_browser/attach", "chrome_browser_attach"),
        ("/v1/dictation/stream", "dictation"),
        ("/v1/factory/updates", "factory_updates"),
        ("/v1/hosts/h1/tunnel", "host_tunnel"),
        ("/v1/runners/r1/tunnel", "runner_tunnel"),
        ("/v1/sessions/s1", None),
        ("/v1/sessions/updates/extra", None),
    ],
)
def test_websocket_endpoint_name(path: str, name: str | None) -> None:
    assert websocket_endpoint_name(path) == name


def test_config_without_limits_limits_nothing() -> None:
    assert websocket_limits_from_config({}) is NO_WEBSOCKET_LIMITS
    assert websocket_limits_from_config({"traffic_limits": {}}) is NO_WEBSOCKET_LIMITS
    assert (
        websocket_limits_from_config({"traffic_limits": {"websocket": {}}}) is NO_WEBSOCKET_LIMITS
    )


def test_config_parses_endpoint_limits() -> None:
    limits = websocket_limits_from_config(
        {
            "traffic_limits": {
                "websocket": {
                    "sessions_updates": {
                        "max_message_bytes": 65536,
                        "messages_per_second": 5,
                        "burst": 20,
                    },
                    "terminal_attach": {"max_message_bytes": 1048576},
                }
            }
        }
    )
    assert limits.endpoints == {
        "sessions_updates": WebSocketMessageLimit(
            max_message_bytes=65536, messages_per_second=5.0, burst=20
        ),
        "terminal_attach": WebSocketMessageLimit(max_message_bytes=1048576),
    }


@pytest.mark.parametrize(
    "endpoint_config",
    [
        {"messages_per_second": 0},
        {"messages_per_second": -1},
        {"messages_per_second": "fast"},
        {"burst": 0},
        {"burst": 2.5},
        {"max_message_bytes": True},
        {"max_message_bytes": 0},
        {"messages_per_sec": 5, "burst": 10},
        {"max_message_size": 1000},
        {"burst": 10},
    ],
)
def test_config_rejects_invalid_values(endpoint_config: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        websocket_limits_from_config(
            {"traffic_limits": {"websocket": {"sessions_updates": endpoint_config}}}
        )


def test_config_rejects_unknown_section_key() -> None:
    with pytest.raises(ValueError, match="unknown key"):
        websocket_limits_from_config({"traffic_limits": {"websockets": {}}})


def test_config_rejects_unknown_endpoint() -> None:
    with pytest.raises(ValueError, match="unknown WebSocket endpoint"):
        websocket_limits_from_config(
            {"traffic_limits": {"websocket": {"session_updates": {"messages_per_second": 5}}}}
        )


def test_burst_defaults_to_one_second_of_rate() -> None:
    assert WebSocketMessageLimit(messages_per_second=7.5).bucket_size == 8
    assert WebSocketMessageLimit(messages_per_second=0.2).bucket_size == 1
    assert WebSocketMessageLimit(messages_per_second=5, burst=20).bucket_size == 20


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(traffic_limits.time, "monotonic", fake)
    return fake


def _limits(**endpoints: WebSocketMessageLimit) -> WebSocketLimits:
    return WebSocketLimits(endpoints=MappingProxyType(endpoints))


def _app(limits: object, handler_events: list[str]) -> TestClient:
    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    handler_events.append(f"disconnect:{message.get('code')}")
                    # A send after the limiter closed the socket is dropped, not raised.
                    await websocket.send_text("late")
                    return
                await websocket.send_text(message.get("text") or "bytes")
        finally:
            handler_events.append("handler_done")

    async def ok(_request: object) -> PlainTextResponse:
        return PlainTextResponse("ok")

    app = Starlette(
        routes=[
            WebSocketRoute("/v1/sessions/updates", echo),
            WebSocketRoute("/v1/dictation/stream", echo),
            Route("/v1/sessions", ok),
        ]
    )
    app.add_middleware(WebSocketMessageLimitsMiddleware, limits=limits)
    return TestClient(app)


def test_rate_limit_closes_with_try_again_later(clock: _Clock) -> None:
    events: list[str] = []
    limits = _limits(sessions_updates=WebSocketMessageLimit(messages_per_second=2, burst=3))
    with _app(limits, events).websocket_connect("/v1/sessions/updates") as ws:
        for index in range(3):
            ws.send_text(f"m{index}")
            assert ws.receive_text() == f"m{index}"
        ws.send_text("over")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == WS_CLOSE_TRY_AGAIN_LATER
    assert json.loads(closed.value.reason) == {
        "code": "rate_limited",
        "limit": "ws_messages",
        "retry_after_s": 2,
    }
    assert events == [f"disconnect:{WS_CLOSE_TRY_AGAIN_LATER}", "handler_done"]


def test_rate_limit_refills_over_time(clock: _Clock) -> None:
    limits = _limits(sessions_updates=WebSocketMessageLimit(messages_per_second=2, burst=2))
    with _app(limits, []).websocket_connect("/v1/sessions/updates") as ws:
        for _ in range(3):
            ws.send_text("a")
            assert ws.receive_text() == "a"
            ws.send_text("b")
            assert ws.receive_text() == "b"
            clock.now += 1.0  # two more tokens


def test_oversized_text_closes_with_message_too_big(clock: _Clock) -> None:
    limits = _limits(sessions_updates=WebSocketMessageLimit(max_message_bytes=64))
    with _app(limits, []).websocket_connect("/v1/sessions/updates") as ws:
        ws.send_text("x" * 64)
        assert ws.receive_text() == "x" * 64
        # 40 characters but 80 UTF-8 bytes.
        ws.send_text("é" * 40)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == WS_CLOSE_MESSAGE_TOO_BIG
    assert json.loads(closed.value.reason) == {
        "code": "message_too_big",
        "limit": "ws_message_bytes",
        "max_bytes": 64,
    }


def test_oversized_bytes_close_with_message_too_big(clock: _Clock) -> None:
    limits = _limits(sessions_updates=WebSocketMessageLimit(max_message_bytes=8))
    with _app(limits, []).websocket_connect("/v1/sessions/updates") as ws:
        ws.send_bytes(b"123456789")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == WS_CLOSE_MESSAGE_TOO_BIG


def test_unconfigured_endpoint_and_http_pass_through(clock: _Clock) -> None:
    limits = _limits(sessions_updates=WebSocketMessageLimit(messages_per_second=1, burst=1))
    client = _app(limits, [])
    with client.websocket_connect("/v1/dictation/stream") as ws:
        for index in range(20):
            ws.send_text(str(index))
            assert ws.receive_text() == str(index)
    assert client.get("/v1/sessions").text == "ok"


def test_callable_source_is_read_per_connection(clock: _Clock) -> None:
    current = {"limits": NO_WEBSOCKET_LIMITS}
    client = _app(lambda: current["limits"], [])
    with client.websocket_connect("/v1/sessions/updates") as ws:
        for _ in range(5):
            ws.send_text("free")
            assert ws.receive_text() == "free"
    current["limits"] = _limits(
        sessions_updates=WebSocketMessageLimit(messages_per_second=1, burst=1)
    )
    with client.websocket_connect("/v1/sessions/updates") as ws:
        ws.send_text("one")
        assert ws.receive_text() == "one"
        ws.send_text("two")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == WS_CLOSE_TRY_AGAIN_LATER


def test_failing_source_limits_nothing(clock: _Clock) -> None:
    def broken() -> WebSocketLimits:
        raise RuntimeError("flag service down")

    with _app(broken, []).websocket_connect("/v1/sessions/updates") as ws:
        for _ in range(5):
            ws.send_text("still open")
            assert ws.receive_text() == "still open"
