"""Share identical polling reads only while their execution is in flight."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent.db.db_models import current_workspace_id
from omnigent.debug_logging import current_user_id
from omnigent.server.auth import end_http_identity_share
from omnigent.server.feature_flags import DeploymentGate, deployment_gate_enabled

SINGLE_FLIGHT_ENV = "OMNIGENT_POLL_SINGLE_FLIGHT"
HOT_POLL_ROUTES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/health$",
        r"^/v1/hosts$",
        r"^/v1/hosts/[^/]+$",
        r"^/v1/hosts/[^/]+/harnesses/[^/]+/model-options$",
        r"^/v1/hosts/[^/]+/(mcp-servers|plugins)$",
        r"^/v1/sandbox-providers/[^/]+/harnesses/[^/]+/model-options$",
        r"^/v1/factory/shared-projects$",
        r"^/v1/projects/[^/]+$",
        r"^/v1/projects/[^/]+/factory/(beta/spend|mandate-proposals)$",
        r"^/v1/projects/[^/]+/identities$",
        r"^/v1/projects/[^/]+/telemetry$",
        r"^/v1/projects/[^/]+/tickets$",
        r"^/v1/projects/[^/]+/tickets/(summary|stages|lanes|counts)$",
        r"^/v1/scheduled-tasks/[^/]+/(runs|run-steps|run-pull-requests|run-stats)$",
        r"^/v1/workflows/[^/]+/runs$",
        r"^/v1/workflows/[^/]+/runs/[^/]+/descendant_runs$",
        r"^/v1/sessions$",
        r"^/v1/sessions/[^/]+$",
        r"^/v1/sessions/[^/]+/live-mcp-servers$",
        r"^/v1/sessions/[^/]+/(child_sessions|descendants|agent_costs)$",
        r"^/v1/sessions/[^/]+/labels$",
        r"^/v1/sessions/[^/]+/resources/environments/[^/]+/changes$",
        r"^/v1/sessions/[^/]+/resources/github$",
        r"^/v1/sessions/[^/]+/resources/github/(changes|commits|review-threads)$",
        r"^/v1/sessions/[^/]+/resources/github/review-threads/[^/]+/comments$",
    )
)
_MAX_SHARED_BODY_BYTES = 8 * 1024 * 1024


def single_flight_enabled() -> bool:
    """Whether identical in-flight polls share one execution."""
    return os.environ.get(SINGLE_FLIGHT_ENV, "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _flight_key(scope: Scope) -> tuple[Any, ...]:
    headers = tuple((name.lower(), value) for name, value in scope.get("headers", ()))
    client = scope.get("client") or ("", 0)
    key = (
        current_workspace_id(),
        current_user_id(),
        scope.get("root_path", ""),
        scope.get("path", ""),
        scope.get("query_string", b""),
        client[0],
        headers,
    )
    if len({name for name, _ in headers}) != len(headers):
        # Consumers can interpret duplicate headers differently; never share these requests.
        return (*key, object())
    return key


def _shareable(messages: Iterable[Message]) -> bool:
    start = next((m for m in messages if m["type"] == "http.response.start"), None)
    if start is None or start.get("status") != 200:
        return False
    last = None
    for message in messages:
        if message["type"] == "http.response.body":
            last = message
    return (
        last is not None
        and not last.get("more_body", False)
        and not any(name.lower() == b"set-cookie" for name, _ in start.get("headers", ()))
    )


def _copy_message(message: Message) -> Message:
    copied = dict(message)
    if message["type"] == "http.response.start":
        copied["headers"] = list(message.get("headers", ()))
    return copied


@dataclass
class _Result:
    messages: list[Message]
    shareable: bool
    streaming: bool
    route: Any = None
    # fastapi 0.162's prefix-applied view of `route` (scope["fastapi"]
    # ["effective_route_context"]); route-template readers need it, because
    # the original route object's path lacks the include prefix.
    route_context: Any = None


@dataclass
class _Flight:
    task: asyncio.Task[_Result]
    send: Send | None
    waiters: int = 0


async def _empty_request() -> Message:
    # Poll routes have no request body; their build must outlive any one connection.
    await asyncio.Future()
    return {"type": "http.disconnect"}


async def _disconnected(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


class PollSingleFlightMiddleware:
    """Identical GETs on hot poll routes share a bounded successful response."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: tuple[re.Pattern[str], ...] = HOT_POLL_ROUTES,
        max_body_bytes: int = _MAX_SHARED_BODY_BYTES,
        enabled: DeploymentGate = True,
    ) -> None:
        self.app = app
        self._routes = routes
        self._max_body_bytes = max_body_bytes
        self._enabled = enabled
        self._flights: dict[tuple[Any, ...], _Flight] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") != "GET"
            or not any(route.match(scope.get("path", "")) for route in self._routes)
            or not deployment_gate_enabled(self._enabled, "serving_capacity")
        ):
            await self.app(scope, receive, send)
            return
        key = _flight_key(scope)
        flight = self._flights.get(key)
        leading = flight is None
        if flight is None:
            flight = _Flight(task=asyncio.create_task(self._build(scope, key)), send=send)
            self._flights[key] = flight
        flight.waiters += 1
        disconnected = asyncio.create_task(_disconnected(receive))
        try:
            await asyncio.wait((flight.task, disconnected), return_when=asyncio.FIRST_COMPLETED)
            if disconnected.done():
                return
            try:
                result = flight.task.result()
            except Exception:
                # A failed leading read leaves each follower to run independently.
                if leading:
                    raise
                result = _Result([], False, False)
            if leading:
                if not result.streaming:
                    for message in result.messages:
                        await send(_copy_message(message))
            elif result.shareable:
                if result.route is not None:
                    scope["route"] = result.route
                if result.route_context is not None:
                    # Let shared viewers resolve the same full route template
                    # as the leading viewer (see _Result.route_context).
                    fastapi_scope = scope.setdefault("fastapi", {})
                    if isinstance(fastapi_scope, dict):
                        fastapi_scope["effective_route_context"] = result.route_context
                for message in result.messages:
                    await send(_copy_message(message))
            else:
                # Errors and oversized responses retain their per-caller execution.
                async def run_own() -> None:
                    await self.app(scope, _empty_request, send)

                own = asyncio.create_task(run_own())
                try:
                    await asyncio.wait((own, disconnected), return_when=asyncio.FIRST_COMPLETED)
                    if own.done():
                        await own
                finally:
                    own.cancel()
                    with suppress(asyncio.CancelledError):
                        await own
        finally:
            disconnected.cancel()
            with suppress(asyncio.CancelledError):
                await disconnected
            if leading:
                flight.send = None
            flight.waiters -= 1
            if not flight.waiters:
                if self._flights.get(key) is flight:
                    del self._flights[key]
                flight.task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await flight.task

    async def _build(self, scope: Scope, key: tuple[Any, ...]) -> _Result:
        flight = self._flights[key]
        held: list[Message] = []
        body_bytes = 0
        streaming = False

        async def hold(message: Message) -> None:
            nonlocal body_bytes, streaming
            if message["type"] == "http.response.start":
                # The route has started even while its response is buffered here.
                end_http_identity_share(scope)
            if streaming:
                if flight.send is not None:
                    await flight.send(message)
                return
            body_bytes += len(message.get("body", b""))
            held.append(dict(message))
            if body_bytes > self._max_body_bytes:
                streaming = True
                if flight.send is not None:
                    for held_message in held:
                        await flight.send(held_message)
                held.clear()

        try:
            await self.app(scope, _empty_request, hold)
            fastapi_scope = scope.get("fastapi")
            return _Result(
                held,
                not streaming and _shareable(held),
                streaming,
                scope.get("route"),
                route_context=fastapi_scope.get("effective_route_context")
                if isinstance(fastapi_scope, dict)
                else None,
            )
        finally:
            if self._flights.get(key) is flight:
                del self._flights[key]
