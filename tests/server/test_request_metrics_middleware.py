"""The request bookkeeping middleware sends the server what Starlette's BaseHTTPMiddleware sent.

Each case drives ``_RequestMetricsMiddleware`` with a downstream ASGI app that responds,
streams, fails or is cancelled in one way, and checks the messages the server gets and when
and how the bookkeeping ran.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from omnigent import debug_logging
from omnigent.runtime import telemetry
from omnigent.server.app import _RequestMetricsMiddleware, _RequestStart

pytestmark = pytest.mark.asyncio

_handler_value: contextvars.ContextVar[str] = contextvars.ContextVar(
    "handler_value", default="middleware"
)

Downstream = Callable[[dict[str, Any], Any, Any], Awaitable[None]]


class _Server:
    """The server side of one request: what it was sent and how the bookkeeping ran."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.receives = 0
        self.observe: Callable[[], Any] | None = None
        self.observed: list[Any] = []
        # (status, failed, the context value the bookkeeping saw, messages sent before it)
        self.finished: list[tuple[int | None, bool, str, int]] = []

    async def drive(self, downstream: Downstream) -> None:
        def begin(request: Any) -> _RequestStart:
            return _RequestStart(
                request=request,
                request_id="rid-1",
                operation="read",
                audit_route="/r",
                audit_session_id=None,
                started_at=0.0,
            )

        def finish(start: _RequestStart, status: int | None, failed: bool, tally: Any) -> float:
            self.finished.append((status, failed, _handler_value.get(), len(self.sent)))
            return 0.001

        async def receive() -> dict[str, Any]:
            self.receives += 1
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)
            if self.observe is not None:
                self.observed.append(self.observe())

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/r",
            "raw_path": b"/r",
            "root_path": "",
            "query_string": b"",
            "headers": [],
        }
        middleware = _RequestMetricsMiddleware(downstream, begin=begin, finish=finish)
        await middleware(scope, receive, send)


def _start(status: int = 200) -> dict[str, Any]:
    return {"type": "http.response.start", "status": status, "headers": [(b"content-type", b"x")]}


def _body(body: bytes, more_body: bool) -> dict[str, Any]:
    return {"type": "http.response.body", "body": body, "more_body": more_body}


_END = _body(b"", False)
_STARTED = {
    "type": "http.response.start",
    "status": 200,
    "headers": [(b"content-type", b"x"), (b"x-request-id", b"rid-1")],
}


async def _cancelled_inner_task() -> None:
    # A task the handler awaits is cancelled out from under it.
    inner = asyncio.create_task(asyncio.sleep(3600))
    await asyncio.sleep(0)
    inner.cancel()
    await inner


async def test_the_response_is_rechunked_and_recorded_before_its_start_is_sent() -> None:
    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        _handler_value.set("handler")
        await send(_start())
        await send(_body(b"a", True))
        await send(_body(b"", True))
        await send(_body(b"bc", False))
        await send(_body(b"late", False))

    server = _Server()
    await server.drive(downstream)

    assert server.sent == [_STARTED, _body(b"a", True), _body(b"bc", True), _END]
    # Recorded once, before the access-log line, in the context the handler started from.
    assert server.finished == [(200, False, "middleware", 0)]


@pytest.mark.parametrize("fails", [False, True])
async def test_sends_and_what_follows_keep_the_request_values(fails: bool) -> None:
    def values() -> tuple[str | None, str | None]:
        return telemetry.current_session_id(), debug_logging.current_user_id()

    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        telemetry._session_id_var.set("handler-session")
        debug_logging.set_current_user_id("handler-user")
        if fails:
            raise RuntimeError("before responding")
        await send(_start())
        await send(_body(b"a", False))

    async def request() -> tuple[str | None, str | None]:
        telemetry._session_id_var.set("request-session")
        debug_logging.set_current_user_id("request-user")
        server = _Server()
        server.observe = values
        try:
            await server.drive(downstream)
        except RuntimeError:
            assert fails
        assert server.observed == ([] if fails else [("request-session", "request-user")] * 3)
        return values()

    # What runs after the handler, such as the error response, sees the request's values.
    assert await asyncio.create_task(request()) == ("request-session", "request-user")


async def test_a_failure_mid_stream_still_ends_the_body() -> None:
    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        await send(_start())
        await send(_body(b"a", True))
        raise RuntimeError("mid-stream")

    server = _Server()
    with pytest.raises(RuntimeError, match="mid-stream"):
        await server.drive(downstream)

    assert server.sent == [_STARTED, _body(b"a", True), _END]
    assert server.finished == [(200, False, "middleware", 0)]


async def test_a_failure_before_responding_is_recorded_and_raised_with_its_cause() -> None:
    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        try:
            raise KeyError("inner")
        except KeyError:
            raise RuntimeError("boom") from None

    server = _Server()
    with pytest.raises(RuntimeError, match="boom") as raised:
        await server.drive(downstream)

    assert server.sent == []
    assert server.finished == [(None, True, "middleware", 0)]
    assert raised.value.__suppress_context__


async def _nothing_sent(scope: Any, receive: Any, send: Any) -> None:
    return None


async def _bare_cancellation(scope: Any, receive: Any, send: Any) -> None:
    await _cancelled_inner_task()


@pytest.mark.parametrize("downstream", [_nothing_sent, _bare_cancellation])
async def test_a_handler_that_never_responds_gets_the_client_closed_499(
    downstream: Downstream,
) -> None:
    server = _Server()
    await server.drive(downstream)

    assert [message["type"] for message in server.sent] == [
        "http.response.start",
        "http.response.body",
    ]
    assert server.sent[0]["status"] == 499
    assert (b"x-request-id", b"rid-1") in server.sent[0]["headers"]
    assert server.finished == [(499, False, "middleware", 0)]


async def test_a_bare_cancellation_mid_stream_ends_the_body() -> None:
    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        await send(_start())
        await send(_body(b"a", True))
        await _cancelled_inner_task()

    server = _Server()
    await server.drive(downstream)

    assert server.sent == [_STARTED, _body(b"a", True), _END]


async def test_cancelling_the_request_itself_propagates() -> None:
    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.sleep(3600)

    server = _Server()
    request = asyncio.create_task(server.drive(downstream))
    await asyncio.sleep(0.01)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert server.sent == []
    assert server.finished == [(None, False, "middleware", 0)]


async def test_a_receive_after_the_response_ends_reads_as_a_disconnect() -> None:
    received: list[str] = []

    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        received.append((await receive())["type"])
        await send(_start())
        await send(_body(b"done", False))
        received.append((await receive())["type"])

    server = _Server()
    await server.drive(downstream)

    assert received == ["http.request", "http.disconnect"]
    assert server.receives == 1


async def test_other_connections_pass_straight_through() -> None:
    seen: list[str] = []

    async def downstream(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])
        await send({"type": "websocket.accept"})

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    def refuse(*args: Any) -> Any:
        raise AssertionError("bookkeeping ran for a websocket")

    middleware = _RequestMetricsMiddleware(downstream, begin=refuse, finish=refuse)
    await middleware({"type": "websocket"}, None, send)

    assert seen == ["websocket"]
    assert sent == [{"type": "websocket.accept"}]
