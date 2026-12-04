"""Share one execution among identical polling reads that are in flight together.

Every open tab polls the same few reads (ticket lanes, a session, the team, the
session list), and a slow server makes the web app cancel and resend them. Each
copy used to run the whole handler. Here, a GET for an allow-listed route that
matches one already running, with the same path, query, client address and
request headers (credentials included), waits for that run and gets the same
response. A run always finishes, even when its caller leaves, because some of
these reads also repair state.

Only complete, successful responses of a bounded size are shared; anything else
makes the waiting requests run on their own. Set ``OMNIGENT_POLL_SINGLE_FLIGHT=0``
to turn it off.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_logger = logging.getLogger(__name__)

SINGLE_FLIGHT_ENV = "OMNIGENT_POLL_SINGLE_FLIGHT"
# Polled reads that are safe to share between identical callers.
HOT_POLL_ROUTES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/v1/projects/[^/]+$",
        r"^/v1/projects/[^/]+/identities$",
        r"^/v1/projects/[^/]+/tickets$",
        r"^/v1/projects/[^/]+/tickets/summary$",
        r"^/v1/projects/[^/]+/tickets/stages$",
        r"^/v1/sessions$",
        r"^/v1/sessions/[^/]+$",
        r"^/v1/sessions/[^/]+/labels$",
    )
)
# Headers that differ per request without changing the answer.
_VOLATILE_HEADERS = frozenset(
    {
        b"baggage",
        b"connection",
        b"priority",
        b"referer",
        b"sentry-trace",
        b"traceparent",
        b"tracestate",
        b"x-amzn-trace-id",
        b"x-request-id",
    }
)
_MAX_SHARED_BODY_BYTES = 8 * 1024 * 1024


def single_flight_enabled() -> bool:
    """Whether identical in-flight polls share one execution (on by default)."""
    return os.environ.get(SINGLE_FLIGHT_ENV, "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


@dataclass
class _Flight:
    """One running execution and the identical requests waiting on it."""

    result: asyncio.Future[list[Message] | None]
    waiters: int = 0


def _flight_key(scope: Scope) -> tuple[Any, ...]:
    # Every non-tracing header counts, so callers differing only in an agent's
    # orchestration-source header (board tools behind one address) never share.
    headers = tuple(
        sorted(
            (name.lower(), value)
            for name, value in scope.get("headers", ())
            if name.lower() not in _VOLATILE_HEADERS
        )
    )
    client = scope.get("client") or ("", 0)
    return (scope.get("path", ""), scope.get("query_string", b""), client[0], headers)


def _shareable(messages: Iterable[Message]) -> bool:
    start = next((m for m in messages if m["type"] == "http.response.start"), None)
    if start is None or start.get("status") != 200:
        return False
    last = None
    for message in messages:
        if message["type"] == "http.response.body":
            last = message
    return last is not None and not last.get("more_body", False)


def _with_fresh_request_id(message: Message) -> Message:
    if message["type"] != "http.response.start":
        return message
    headers = [
        (name, uuid.uuid4().hex.encode() if name.lower() == b"x-request-id" else value)
        for name, value in message.get("headers", [])
    ]
    return {**message, "headers": headers}


class PollSingleFlightMiddleware:
    """ASGI middleware: identical in-flight GETs on hot poll routes share one run."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: tuple[re.Pattern[str], ...] = HOT_POLL_ROUTES,
        max_body_bytes: int = _MAX_SHARED_BODY_BYTES,
    ) -> None:
        self.app = app
        self._routes = routes
        self._max_body_bytes = max_body_bytes
        self._flights: dict[tuple[Any, ...], _Flight] = {}

    def _applies(self, scope: Scope) -> bool:
        if scope["type"] != "http" or scope.get("method") != "GET":
            return False
        path = scope.get("path", "")
        return any(route.match(path) for route in self._routes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._applies(scope):
            await self.app(scope, receive, send)
            return
        key = _flight_key(scope)
        flight = self._flights.get(key)
        if flight is not None:
            await self._follow(flight, scope, receive, send)
            return
        await self._lead(key, scope, receive, send)

    async def _follow(self, flight: _Flight, scope: Scope, receive: Receive, send: Send) -> None:
        flight.waiters += 1
        try:
            # Shielded: a waiting caller that goes away must not cancel the shared run.
            messages = await asyncio.shield(flight.result)
        finally:
            flight.waiters -= 1
        if messages is None:
            await self.app(scope, receive, send)
            return
        for message in messages:
            await send(_with_fresh_request_id(message))

    async def _lead(
        self, key: tuple[Any, ...], scope: Scope, receive: Receive, send: Send
    ) -> None:
        loop = asyncio.get_running_loop()
        flight = _Flight(result=loop.create_future())
        self._flights[key] = flight
        captured: list[Message] = []
        body_bytes = 0
        keep = True

        async def capture(message: Message) -> None:
            nonlocal body_bytes, keep
            if keep:
                body_bytes += len(message.get("body", b""))
                if body_bytes > self._max_body_bytes:
                    keep = False
                    captured.clear()
                else:
                    captured.append(dict(message))
            await send(message)

        completed = False
        try:
            # Runs to the end even if its caller leaves: some of these reads also
            # repair state (the team list heals role sessions) and must not stop halfway.
            await self.app(scope, receive, capture)
            completed = True
        finally:
            if self._flights.get(key) is flight:
                del self._flights[key]
            if not flight.result.done():
                shared = completed and keep and _shareable(captured)
                flight.result.set_result(captured if shared else None)
