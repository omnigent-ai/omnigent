"""Unit tests for per-connection WebSocket message limits."""

from __future__ import annotations

import asyncio
import json
from types import MappingProxyType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

import omnigent.server.traffic_limits as traffic_limits
from omnigent.debug_logging import set_current_user_id
from omnigent.server.traffic_limits import (
    NO_WEBSOCKET_LIMITS,
    WS_CLOSE_MESSAGE_TOO_BIG,
    WS_CLOSE_TRY_AGAIN_LATER,
    WebSocketLimits,
    WebSocketMessageLimit,
    WebSocketMessageLimitsMiddleware,
    WebSocketUserLimit,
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
        {"messages_per_second": 5, "burst": 0},
        {"messages_per_second": 5, "burst": 2.5},
        {"max_message_bytes": True},
        {"max_message_bytes": 0},
        {"messages_per_sec": 5, "burst": 10},
        {"max_message_size": 1000},
        {"burst": 10},
        {"messages_per_second": float("inf")},
        {"messages_per_second": float("nan")},
        {"max_message_bytes": float("inf")},
        {"per_user": None},
        {"per_user": []},
        {"per_user": {"max_conns": 5}},
        {"per_user": {"connect_burst": 5}},
        {"per_user": {"max_connections": 0}},
        {"per_user": {"max_connections": 2.5}},
        {"per_user": {"connects_per_second": 0}},
        {"per_user": {"connects_per_second": float("inf")}},
        {"per_user": {"connects_per_second": 1, "connect_burst": 0}},
    ],
)
def test_config_rejects_invalid_values(endpoint_config: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        websocket_limits_from_config(
            {"traffic_limits": {"websocket": {"sessions_updates": endpoint_config}}}
        )


@pytest.mark.parametrize(
    "config",
    [
        {"traffic_limits": False},
        {"traffic_limits": []},
        {"traffic_limits": {"websocket": []}},
        {"traffic_limits": {"websocket": False}},
        {"traffic_limits": {"websocket": {"sessions_updates": None}}},
    ],
)
def test_config_rejects_malformed_sections(config: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="must be a mapping"):
        websocket_limits_from_config(config)


def test_config_parses_per_user_limits() -> None:
    limits = websocket_limits_from_config(
        {
            "traffic_limits": {
                "websocket": {
                    "sessions_updates": {
                        "per_user": {
                            "max_connections": 20,
                            "connects_per_second": 1,
                            "connect_burst": 20,
                        }
                    },
                    "runner_tunnel": {"per_user": {"max_connections": 200}},
                    "terminal_attach": {"max_message_bytes": 1048576, "per_user": {}},
                }
            }
        }
    )
    assert limits.endpoints == {
        "sessions_updates": WebSocketMessageLimit(
            per_user=WebSocketUserLimit(
                max_connections=20, connects_per_second=1.0, connect_burst=20
            )
        ),
        "runner_tunnel": WebSocketMessageLimit(per_user=WebSocketUserLimit(max_connections=200)),
        "terminal_attach": WebSocketMessageLimit(max_message_bytes=1048576),
    }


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
    monkeypatch.setattr(traffic_limits, "_monotonic", fake)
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


def test_tiny_rate_caps_the_retry_hint(clock: _Clock) -> None:
    limits = _limits(sessions_updates=WebSocketMessageLimit(messages_per_second=1e-310, burst=1))
    with _app(limits, []).websocket_connect("/v1/sessions/updates") as ws:
        ws.send_text("only")
        assert ws.receive_text() == "only"
        ws.send_text("over")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == WS_CLOSE_TRY_AGAIN_LATER
    assert json.loads(closed.value.reason)["retry_after_s"] == 60


def test_limiter_sends_one_close_and_nothing_after_it(clock: _Clock) -> None:
    sent: list[dict[str, object]] = []
    inbound = iter(
        [{"type": "websocket.connect"}] + [{"type": "websocket.receive", "text": "frame"}] * 3
    )

    async def handler(scope: object, receive: object, send: object) -> None:
        await receive()  # type: ignore[operator]
        await send({"type": "websocket.accept"})  # type: ignore[operator]
        while (await receive())["type"] == "websocket.receive":  # type: ignore[operator]
            await send({"type": "websocket.send", "text": "reply"})  # type: ignore[operator]
        # Normal cleanup after the disconnect: a late frame and a clean close.
        await send({"type": "websocket.send", "text": "late"})  # type: ignore[operator]
        await send({"type": "websocket.close", "code": 1000})  # type: ignore[operator]

    async def receive() -> dict[str, object]:
        return next(inbound)

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    limits = _limits(sessions_updates=WebSocketMessageLimit(messages_per_second=1, burst=2))
    middleware = WebSocketMessageLimitsMiddleware(handler, limits)  # type: ignore[arg-type]
    scope = {"type": "websocket", "path": "/v1/sessions/updates", "root_path": ""}
    asyncio.run(middleware(scope, receive, send))  # type: ignore[arg-type]
    assert [m["type"] for m in sent] == [
        "websocket.accept",
        "websocket.send",
        "websocket.send",
        "websocket.close",
    ]
    assert sent[-1]["code"] == WS_CLOSE_TRY_AGAIN_LATER


def test_failed_close_write_still_delivers_the_disconnect(clock: _Clock) -> None:
    sent: list[dict[str, object]] = []
    events: list[str] = []
    inbound = iter(
        [{"type": "websocket.connect"}] + [{"type": "websocket.receive", "text": "frame"}] * 3
    )

    async def handler(scope: object, receive: object, send: object) -> None:
        await receive()  # type: ignore[operator]
        await send({"type": "websocket.accept"})  # type: ignore[operator]
        while True:
            message = await receive()  # type: ignore[operator]
            if message["type"] != "websocket.receive":
                events.append(f"disconnect:{message.get('code')}")
                await send({"type": "websocket.send", "text": "late"})  # type: ignore[operator]
                return
            await send({"type": "websocket.send", "text": "reply"})  # type: ignore[operator]

    async def receive() -> dict[str, object]:
        return next(inbound)

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "websocket.close":
            raise OSError("transport closed")
        sent.append(message)

    limits = _limits(sessions_updates=WebSocketMessageLimit(messages_per_second=1, burst=2))
    middleware = WebSocketMessageLimitsMiddleware(handler, limits)  # type: ignore[arg-type]
    scope = {"type": "websocket", "path": "/v1/sessions/updates", "root_path": ""}
    asyncio.run(middleware(scope, receive, send))  # type: ignore[arg-type]
    assert events == [f"disconnect:{WS_CLOSE_TRY_AGAIN_LATER}"]
    assert [m["type"] for m in sent] == ["websocket.accept", "websocket.send", "websocket.send"]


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


@pytest.mark.parametrize(
    ("text", "limit", "exceeds"),
    [
        ("é" * 5, 10, False),  # exactly the limit
        ("é" * 5, 9, True),
        ("aé" * 4 + "€", 15, False),  # slices split between 1-, 2- and 3-byte characters
        ("aé" * 4 + "€", 14, True),
        ("€" * 9, 27, False),
        ("€" * 9, 26, True),
    ],
)
def test_text_size_is_exact_across_measuring_slices(
    monkeypatch: pytest.MonkeyPatch, text: str, limit: int, exceeds: bool
) -> None:
    monkeypatch.setattr(traffic_limits, "_MEASURE_SLICE_CHARS", 4)
    assert (len(text.encode("utf-8")) > limit) is exceeds
    assert asyncio.run(traffic_limits._text_exceeds(text, limit)) is exceeds


def test_large_text_is_measured_off_the_loop_and_stops_once_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(traffic_limits, "_MEASURE_SLICE_CHARS", 4)
    offloaded: list[object] = []
    original_to_thread = asyncio.to_thread

    async def recording_to_thread(func: Any, /, *args: Any) -> Any:
        offloaded.append(func)
        return await original_to_thread(func, *args)

    monkeypatch.setattr(traffic_limits.asyncio, "to_thread", recording_to_thread)
    measured: list[int] = []

    class CountingStr(str):
        def __getitem__(self, key: Any) -> Any:
            measured.append(1)
            return str.__getitem__(self, key)

    exceeds = traffic_limits._text_exceeds
    assert asyncio.run(exceeds("x" * 1_000, 999)) is True  # ASCII: from the flag
    assert asyncio.run(exceeds("é" * 4, 8)) is False  # one slice, on the loop
    assert offloaded == []
    # 1,000 characters is 250 slices; it's over the limit after the second.
    assert asyncio.run(exceeds(CountingStr("é" * 1_000), 12)) is True
    assert offloaded == [traffic_limits._utf8_exceeds]
    assert len(measured) == 2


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


def test_callable_source_is_read_once_per_connection(clock: _Clock) -> None:
    current = {"limits": NO_WEBSOCKET_LIMITS}
    reads: list[int] = []

    def source() -> WebSocketLimits:
        reads.append(1)
        return current["limits"]

    client = _app(source, [])
    with client.websocket_connect("/v1/sessions/updates") as ws:
        ws.send_text("free")
        assert ws.receive_text() == "free"
        # A change made while this connection is open applies to new connections only.
        current["limits"] = _limits(
            sessions_updates=WebSocketMessageLimit(messages_per_second=1, burst=1)
        )
        for _ in range(5):
            ws.send_text("free")
            assert ws.receive_text() == "free"
    assert len(reads) == 1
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


_ALICE = ("sessions_updates", "alice@example.com")


def test_user_connections_cap_and_release() -> None:
    users = traffic_limits._UserConnections()
    limit = WebSocketUserLimit(max_connections=2)
    assert users.admit(_ALICE, limit) is None
    assert users.admit(_ALICE, limit) is None
    assert users.admit(_ALICE, limit) == ("ws_connections", 30)
    # Other users and other endpoints have their own counts.
    assert users.admit(("sessions_updates", "bob@example.com"), limit) is None
    assert users.admit(("terminal_attach", "alice@example.com"), limit) is None
    users.release(_ALICE)
    assert users.admit(_ALICE, limit) is None


def test_user_connect_rate_spends_burst_then_refills(clock: _Clock) -> None:
    users = traffic_limits._UserConnections()
    limit = WebSocketUserLimit(connects_per_second=0.5, connect_burst=2)
    assert [users.admit(_ALICE, limit) for _ in range(3)] == [None, None, ("ws_connects", 2)]
    clock.now += 1.0  # half a token: one more second to wait
    assert users.admit(_ALICE, limit) == ("ws_connects", 1)
    clock.now += 1.0
    assert users.admit(_ALICE, limit) is None
    clock.now += 100.0  # refill stops at the burst
    assert [users.admit(_ALICE, limit) for _ in range(3)] == [None, None, ("ws_connects", 2)]


def test_tiny_connect_rate_caps_the_retry_hint(clock: _Clock) -> None:
    users = traffic_limits._UserConnections()
    limit = WebSocketUserLimit(connects_per_second=1e-310, connect_burst=1)
    assert users.admit(_ALICE, limit) is None
    assert users.admit(_ALICE, limit) == ("ws_connects", 60)


def test_connect_buckets_stay_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(traffic_limits, "MAX_TRACKED_CONNECT_BUCKETS", 3)
    users = traffic_limits._UserConnections()
    limit = WebSocketUserLimit(connects_per_second=1)
    for index in range(10):
        users.admit(("sessions_updates", f"user{index}@example.com"), limit)
    assert len(users._buckets) == 3


def _user_app(limits: object, handler_events: list[str]) -> TestClient:
    """An app whose endpoint binds the caller's user before accepting, as real endpoints do."""

    async def updates(websocket: WebSocket) -> None:
        set_current_user_id(websocket.headers.get("x-user"))
        await websocket.accept()
        handler_events.append("started")
        if websocket.headers.get("x-fail"):
            raise RuntimeError("endpoint failed")
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            await websocket.send_text(message.get("text") or "")

    app = Starlette(routes=[WebSocketRoute("/v1/sessions/updates", updates)])
    app.add_middleware(WebSocketMessageLimitsMiddleware, limits=limits)
    return TestClient(app)


def _connect(client: TestClient, user: str | None = None, **headers: str) -> object:
    if user is not None:
        headers["x-user"] = user
    return client.websocket_connect("/v1/sessions/updates", headers=headers)


def _echoes(ws: object, text: str) -> bool:
    ws.send_text(text)  # type: ignore[attr-defined]
    return ws.receive_text() == text  # type: ignore[attr-defined]


def _refusal(ws: object) -> tuple[int, dict[str, object]]:
    with pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_text()  # type: ignore[attr-defined]
    return closed.value.code, json.loads(closed.value.reason)


def test_connection_over_a_users_cap_is_accepted_then_closed() -> None:
    events: list[str] = []
    limits = _limits(
        sessions_updates=WebSocketMessageLimit(per_user=WebSocketUserLimit(max_connections=1))
    )
    client = _user_app(limits, events)
    with _connect(client, "alice@example.com") as first:
        assert _echoes(first, "hi")
        with _connect(client, "alice@example.com") as second:
            code, reason = _refusal(second)
        assert code == WS_CLOSE_TRY_AGAIN_LATER
        assert reason == {"code": "rate_limited", "limit": "ws_connections", "retry_after_s": 30}
        # The refused connection's endpoint stopped at its accept.
        assert events == ["started"]
        with _connect(client, "bob@example.com") as other_user:
            assert _echoes(other_user, "hello")
        assert _echoes(first, "still open")
    # Closing Alice's connection freed her slot.
    with _connect(client, "alice@example.com") as again:
        assert _echoes(again, "back")


def test_reconnects_beyond_the_connect_burst_are_refused(clock: _Clock) -> None:
    limits = _limits(
        sessions_updates=WebSocketMessageLimit(
            per_user=WebSocketUserLimit(connects_per_second=0.5, connect_burst=2)
        )
    )
    client = _user_app(limits, [])
    for _ in range(2):
        with _connect(client, "alice@example.com") as ws:
            assert _echoes(ws, "hi")
    with _connect(client, "alice@example.com") as ws:
        assert _refusal(ws) == (
            WS_CLOSE_TRY_AGAIN_LATER,
            {"code": "rate_limited", "limit": "ws_connects", "retry_after_s": 2},
        )
    clock.now += 2.0
    with _connect(client, "alice@example.com") as ws:
        assert _echoes(ws, "back")


def test_connections_without_a_bound_user_are_not_limited() -> None:
    limits = _limits(
        sessions_updates=WebSocketMessageLimit(per_user=WebSocketUserLimit(max_connections=1))
    )
    client = _user_app(limits, [])
    with _connect(client) as first, _connect(client) as second:
        assert _echoes(first, "one")
        assert _echoes(second, "two")


def test_a_failed_endpoint_releases_its_slot() -> None:
    limits = _limits(
        sessions_updates=WebSocketMessageLimit(per_user=WebSocketUserLimit(max_connections=1))
    )
    client = _user_app(limits, [])
    with pytest.raises(RuntimeError, match="endpoint failed"):
        with _connect(client, "alice@example.com", **{"x-fail": "1"}) as ws:
            ws.receive_text()  # type: ignore[attr-defined]
    with _connect(client, "alice@example.com") as ws:
        assert _echoes(ws, "slot is free")
