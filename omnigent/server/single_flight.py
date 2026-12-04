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

A shared response is also kept for a few seconds (``OMNIGENT_POLL_CACHE_TTL_S``,
``0`` turns it off) and carries a weak ETag; a matching ``If-None-Match`` gets a 304.
A kept response is served only while nothing it depends on has been written since
its read started: any non-GET request from the same credentials, one under the same
project or session path, or one that changes sharing or permissions. A session's
runner and agent traffic (events, MCP calls, policy checks) marks only that session,
so the session list shows it once its kept entry expires, as it does any write that
doesn't come through those paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Iterable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent.server.request_ids import new_request_id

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
# Headers that differ per request without changing the answer. Conditional
# headers are checked per caller when a shared response is replayed.
_VOLATILE_HEADERS = frozenset(
    {
        b"baggage",
        b"connection",
        b"if-modified-since",
        b"if-none-match",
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


POLL_CACHE_TTL_ENV = "OMNIGENT_POLL_CACHE_TTL_S"
DEFAULT_POLL_CACHE_TTL_S = 3.0
_MAX_CACHE_ENTRIES = 2000
_MAX_CACHE_BYTES = 256 * 1024 * 1024
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Headers that say who is calling: a write from them makes their kept reads stale.
# Per-launch agent headers (launch or terminal IDs) are left out on purpose.
_IDENTITY_HEADERS = frozenset(
    {
        b"authorization",
        b"cookie",
        b"x-forwarded-access-token",
        b"x-forwarded-email",
        b"x-forwarded-preferred-username",
        b"x-forwarded-user",
        b"x-omnigent-orchestration-source",
        b"x-omnigent-runner-tunnel-token",
    }
)
# Writes that can change who may read what; every kept read depends on them.
_ACCESS_WRITE = re.compile(r"/(shares|sharing|permissions|owner|transfer)(/|$)")
_PROJECT_PATH = re.compile(r"^/v1/projects/([^/]+)")
# The parts of a project a kept read can depend on. Every read depends on the record,
# so a write outside the routes named below marks all of them, as one key used to.
_PROJECT_PARTS = ("record", "roles", "stages", "tickets")
_PROJECT_READS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"^/v1/projects/[^/]+$"), ("record", "roles", "stages")),
    (re.compile(r"^/v1/projects/[^/]+/identities$"), ("record", "roles")),
    (re.compile(r"^/v1/projects/[^/]+/tickets/stages$"), ("record", "stages")),
)
_PROJECT_WRITES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"^/v1/projects/[^/]+/tickets/stages(/|$)"), ("stages", "tickets")),
    (re.compile(r"^/v1/projects/[^/]+/tickets(/|$)"), ("tickets",)),
    (re.compile(r"^/v1/projects/[^/]+/identities(/|$)"), ("roles",)),
)
# With usage, the stage list also says which stages hold tickets. Only the values the
# route reads as true count: the web sends ``include_usage=false`` on every plain read.
_STAGES_WITH_USAGE = re.compile(rb"(^|&)include_usage=(1|t|true|y|yes|on)(&|$)", re.IGNORECASE)
_SESSION_PATH = re.compile(r"^/v1/sessions/([^/]+)")
# A session's steady runner and agent traffic: it changes that session, not the list.
_SESSION_CHANNEL_WRITE = re.compile(r"^/v1/sessions/[^/]+/(events|mcp|policies/evaluate)(/|$)")


def poll_cache_ttl_s() -> float:
    """How long a shared poll response is kept; ``0`` keeps none."""
    raw = os.environ.get(POLL_CACHE_TTL_ENV, "").strip()
    if not raw:
        return DEFAULT_POLL_CACHE_TTL_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        _logger.warning("Ignoring %s=%r: not a number", POLL_CACHE_TTL_ENV, raw)
        return DEFAULT_POLL_CACHE_TTL_S


def _viewer(scope: Scope) -> tuple[tuple[bytes, bytes], ...]:
    return tuple(
        sorted(
            (name.lower(), value)
            for name, value in scope.get("headers", ())
            if name.lower() in _IDENTITY_HEADERS
        )
    )


def _project_scopes(
    path: str, rules: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...], default: tuple[str, ...]
) -> tuple[tuple[str, ...], ...]:
    project = _PROJECT_PATH.match(path)
    if project is None:
        return ()
    parts = next((parts for pattern, parts in rules if pattern.match(path)), default)
    return tuple(("project", project.group(1), part) for part in parts)


def _read_scopes(path: str, query: bytes = b"") -> tuple[tuple[str, ...], ...]:
    """The data a polled read depends on: the session list, one session or parts of a project."""
    if path == "/v1/sessions":
        return (("sessions",),)
    session = _SESSION_PATH.match(path)
    if session:
        return (("session", session.group(1)),)
    scopes = _project_scopes(path, _PROJECT_READS, _PROJECT_PARTS)
    if scopes and path.endswith("/tickets/stages") and _STAGES_WITH_USAGE.search(query):
        scopes = (*scopes, (*scopes[0][:2], "tickets"))
    return scopes


def _write_scopes(path: str) -> tuple[tuple[str, ...], ...]:
    """The data a write changes; a session's channel traffic marks only that session."""
    session = _SESSION_PATH.match(path)
    if session:
        if _SESSION_CHANNEL_WRITE.match(path):
            return (("session", session.group(1)),)
        return (("sessions",), ("session", session.group(1)))
    if path == "/v1/sessions":
        return (("sessions",),)
    return _project_scopes(path, _PROJECT_WRITES, ("record",))


def _etag(messages: Iterable[Message]) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for message in messages:
        if message["type"] == "http.response.body":
            digest.update(message.get("body", b""))
    return b'W/"' + digest.hexdigest().encode() + b'"'


def _with_header(message: Message, name: bytes, value: bytes) -> Message:
    headers = [(n, v) for n, v in message.get("headers", []) if n.lower() != name]
    return {**message, "headers": [*headers, (name, value)]}


def _not_modified(start: Message) -> list[Message]:
    keep = {b"etag", b"cache-control", b"vary", b"x-request-id"}
    headers = [(n, v) for n, v in start.get("headers", []) if n.lower() in keep]
    return [
        {"type": "http.response.start", "status": 304, "headers": headers},
        {"type": "http.response.body", "body": b"", "more_body": False},
    ]


def _matches_etag(scope: Scope, etag: bytes) -> bool:
    for name, value in scope.get("headers", ()):
        if name.lower() == b"if-none-match":
            wanted = {tag.strip().removeprefix(b"W/") for tag in value.split(b",")}
            return b"*" in wanted or etag.removeprefix(b"W/") in wanted
    return False


@dataclass
class _Kept:
    """A shared response kept for a short while, and when its read started."""

    expires_at: float
    built_tick: int
    messages: list[Message]
    size: int
    # Every request with this entry's key has these read keys, so they're worked out once.
    read_keys: tuple[Any, ...]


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
        (name, new_request_id().encode() if name.lower() == b"x-request-id" else value)
        for name, value in message.get("headers", [])
    ]
    return {**message, "headers": headers}


_Built = TypeVar("_Built")


@dataclass
class _SharedBuild(Generic[_Built]):
    done: threading.Event = field(default_factory=threading.Event)
    value: _Built | None = None
    succeeded: bool = False
    waiters: int = 0


class SharedBuilds(Generic[_Built]):
    """
    One build per key at a time, for synchronous code on worker threads.

    A caller asking for a key another thread is building waits for that build and gets
    its result, so readers that went stale together pay for one build. If that build
    raised, or takes longer than *wait_s*, the caller builds its own. The result is
    shared as is: callers that change it must copy it first.
    """

    def __init__(self, *, wait_s: float = 10.0) -> None:
        self._wait_s = wait_s
        self._lock = threading.Lock()
        self._running: dict[Hashable, _SharedBuild[_Built]] = {}

    def run(self, key: Hashable, build: Callable[[], _Built]) -> _Built:
        """*build*'s result for *key*, from the build already running if there is one."""
        with self._lock:
            running = self._running.get(key)
            leading = running is None
            if running is None:
                running = self._running[key] = _SharedBuild()
            else:
                running.waiters += 1
        if not leading:
            if running.done.wait(self._wait_s) and running.succeeded:
                return running.value  # type: ignore[return-value]
            return build()
        try:
            running.value = build()
            running.succeeded = True
            return running.value
        finally:
            with self._lock:
                if self._running.get(key) is running:
                    del self._running[key]
            running.done.set()


class AsyncSharedBuilds(Generic[_Built]):
    """
    One build per key at a time on an event loop, for async callers.

    A caller asking for a key that is being built waits for that build. The build runs
    as its own task, shielded, so a caller that goes away doesn't cancel what others wait
    for. If that build raised, a waiting caller builds its own.
    """

    def __init__(self) -> None:
        self._running: dict[Hashable, asyncio.Task[_Built]] = {}

    async def run(self, key: Hashable, build: Callable[[], Awaitable[_Built]]) -> _Built:
        """*build*'s result for *key*, from the build already running if there is one."""
        loop = asyncio.get_running_loop()
        running = self._running.get(key)
        if running is not None and running.get_loop() is loop and not running.done():
            try:
                return await asyncio.shield(running)
            except Exception:  # noqa: BLE001 - only another caller's build failed
                return await build()

        async def leading() -> _Built:
            return await build()

        running = loop.create_task(leading())
        self._running[key] = running

        def finished(done: asyncio.Task[_Built]) -> None:
            if self._running.get(key) is done:
                del self._running[key]

        running.add_done_callback(finished)
        return await asyncio.shield(running)


class PollSingleFlightMiddleware:
    """ASGI middleware: identical GETs on hot poll routes share one run and its result."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: tuple[re.Pattern[str], ...] = HOT_POLL_ROUTES,
        max_body_bytes: int = _MAX_SHARED_BODY_BYTES,
        ttl_s: float | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        self.app = app
        self._routes = routes
        self._max_body_bytes = max_body_bytes
        self._ttl_s = poll_cache_ttl_s() if ttl_s is None else ttl_s
        self._clock = clock
        self._flights: dict[tuple[Any, ...], _Flight] = {}
        self._kept: OrderedDict[tuple[Any, ...], _Kept] = OrderedDict()
        self._kept_bytes = 0
        # Each write records (tick, time) on the keys it touches. A kept response is
        # stale once any key it reads was bumped at or after its read started.
        self._tick = 0
        self._bumped: dict[Any, tuple[int, float]] = {}
        self._last_prune = 0.0

    def _applies(self, scope: Scope) -> bool:
        if scope["type"] != "http" or scope.get("method") != "GET":
            return False
        path = scope.get("path", "")
        return any(route.match(path) for route in self._routes)

    def _read_keys(self, scope: Scope) -> tuple[Any, ...]:
        scopes = _read_scopes(scope.get("path", ""), scope.get("query_string", b""))
        return (("viewer", _viewer(scope)), ("access",), *scopes)

    def _fresh(self, kept: _Kept) -> bool:
        return kept.expires_at > self._clock() and all(
            self._bumped.get(key, (0, 0.0))[0] < kept.built_tick for key in kept.read_keys
        )

    def _bump(self, scope: Scope) -> None:
        if not self._ttl_s:
            return
        path = scope.get("path", "")
        keys: list[Any] = [("viewer", _viewer(scope)), *_write_scopes(path)]
        if _ACCESS_WRITE.search(path):
            keys.append(("access",))
        now = self._clock()
        self._tick += 1
        for key in keys:
            self._bumped[key] = (self._tick, now)
        if now - self._last_prune >= self._ttl_s:
            # A key bumped over a time limit ago can't make any live entry stale:
            # every entry built before that bump has expired.
            cutoff = now - self._ttl_s
            self._bumped = {key: mark for key, mark in self._bumped.items() if mark[1] >= cutoff}
            self._last_prune = now

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("method") not in _READ_METHODS:
            # Bumped before and after, so a read that overlaps the write isn't kept as current.
            self._bump(scope)
            try:
                await self.app(scope, receive, send)
            finally:
                self._bump(scope)
            return
        if not self._applies(scope):
            await self.app(scope, receive, send)
            return
        key = _flight_key(scope)
        kept = self._kept.get(key)
        if kept is not None:
            if self._fresh(kept):
                self._kept.move_to_end(key)
                await self._replay(kept.messages, scope, send)
                return
            self._forget(key)
        flight = self._flights.get(key)
        if flight is not None:
            await self._follow(flight, scope, receive, send)
            return
        await self._lead(key, scope, receive, send)

    def _forget(self, key: tuple[Any, ...]) -> None:
        kept = self._kept.pop(key, None)
        if kept is not None:
            self._kept_bytes -= kept.size

    def _keep(
        self,
        key: tuple[Any, ...],
        built_tick: int,
        started_at: float,
        messages: list[Message],
        read_keys: tuple[Any, ...],
    ) -> None:
        if not self._ttl_s:
            return
        size = sum(len(m.get("body", b"")) for m in messages)
        self._forget(key)
        # Expires a time limit after its read started, which keeps pruning safe.
        self._kept[key] = _Kept(started_at + self._ttl_s, built_tick, messages, size, read_keys)
        self._kept_bytes += size
        while self._kept and (
            len(self._kept) > _MAX_CACHE_ENTRIES or self._kept_bytes > _MAX_CACHE_BYTES
        ):
            oldest = next(iter(self._kept))
            self._forget(oldest)

    async def _replay(self, messages: list[Message], scope: Scope, send: Send) -> None:
        start = messages[0]
        etag = next((v for n, v in start.get("headers", []) if n.lower() == b"etag"), None)
        if etag is not None and _matches_etag(scope, etag):
            messages = _not_modified(start)
        for message in messages:
            await send(_with_fresh_request_id(message))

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
        await self._replay(messages, scope, send)

    async def _lead(
        self, key: tuple[Any, ...], scope: Scope, receive: Receive, send: Send
    ) -> None:
        self._tick += 1
        built_tick, started_at = self._tick, self._clock()
        loop = asyncio.get_running_loop()
        flight = _Flight(result=loop.create_future())
        self._flights[key] = flight
        held: list[Message] = []
        body_bytes = 0
        streaming = False

        async def hold(message: Message) -> None:
            # Held until complete so the response can carry its ETag; one too big to
            # share is passed straight through instead.
            nonlocal body_bytes, streaming
            if streaming:
                await send(message)
                return
            body_bytes += len(message.get("body", b""))
            held.append(dict(message))
            if body_bytes > self._max_body_bytes:
                streaming = True
                for message_held in held:
                    await send(message_held)
                held.clear()

        shared: list[Message] | None = None
        try:
            # Runs to the end even if its caller leaves: some of these reads also
            # repair state (the team list heals role sessions) and must not stop halfway.
            await self.app(scope, receive, hold)
            if not streaming and _shareable(held):
                etag = _etag(held)
                shared = [_with_header(held[0], b"etag", etag), *held[1:]]
        finally:
            if self._flights.get(key) is flight:
                del self._flights[key]
            if not flight.result.done():
                flight.result.set_result(shared)
        if shared is not None:
            self._keep(key, built_tick, started_at, shared, self._read_keys(scope))
            await self._replay(shared, scope, send)
        elif not streaming:
            for message in held:
                await send(message)
