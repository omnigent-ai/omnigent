"""Message and per-user connection limits for the server's WebSocket endpoints.

A WebSocket is one HTTP upgrade followed by an unbounded stream of frames, so
an upstream request limiter sees only the upgrade. Each inbound frame can still
cost real work: a ``watch`` frame on ``/v1/sessions/updates`` reads every
watched session row. These limits bound that work per connection:

- ``max_message_bytes``: a larger frame closes the connection with ``1009``
  (Message Too Big) before the endpoint parses it.
- ``messages_per_second`` and ``burst``: a token bucket per connection. A
  frame that finds the bucket empty closes the connection with ``1013``
  (Try Again Later). The close reason is compact JSON naming the limit and a
  ``retry_after_s`` hint, e.g.
  ``{"code":"rate_limited","limit":"ws_messages","retry_after_s":4}``.

A client can also open many connections, or reconnect for a fresh message
budget. ``per_user`` limits bound that per user and endpoint:

- ``max_connections``: connections a user may hold open at once.
- ``connects_per_second`` and ``connect_burst``: a token bucket for a user's
  new connections.

They're checked when the endpoint accepts a connection, against the user the
endpoint authenticated, so they add no authentication work. Endpoints that
don't bind a user aren't limited per user. A refused connection is accepted
and then closed with ``1013``, naming ``ws_connections`` or ``ws_connects``.
Counts are kept per server process, and connections opened before a limit
was set don't count toward it.

Nothing is limited unless configured. Limits are set per endpoint under
``traffic_limits.websocket`` in the server config, for example::

    traffic_limits:
      websocket:
        sessions_updates:
          max_message_bytes: 65536
          messages_per_second: 5
          burst: 20
          per_user:
            max_connections: 20
            connects_per_second: 1
            connect_burst: 20

Embedders may instead pass ``create_app(websocket_limits=...)`` a
:class:`WebSocketLimits` or a callable returning one. A callable is read once
per new connection, so a change applies to new connections without a restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect

from omnigent.debug_logging import debug_event, request_user_id

_logger = logging.getLogger(__name__)

#: Server config key holding the traffic limits block.
TRAFFIC_LIMITS_CONFIG_KEY = "traffic_limits"

WS_CLOSE_MESSAGE_TOO_BIG = 1009
WS_CLOSE_TRY_AGAIN_LATER = 1013
# The limiter's clock, patchable in tests without freezing the event loop's.
_monotonic = time.monotonic
# Longest reconnect hint a rate-limit close suggests.
_MAX_RETRY_AFTER_S = 60
# Reconnect hint for a user at their connection cap; no refill time applies.
_CONNECTION_CAP_RETRY_AFTER_S = 30
# Per-user connect buckets kept per process; the least recently used are dropped past this.
MAX_TRACKED_CONNECT_BUCKETS = 50_000
_LOG_INTERVAL_S = 10.0

# Canonical WebSocket routes by endpoint name. Matched against the route path
# (base path and mount prefix already stripped).
_WEBSOCKET_ENDPOINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sessions_updates", re.compile(r"/v1/sessions/updates")),
    ("terminal_attach", re.compile(r"/v1/sessions/[^/]+/resources/terminals/[^/]+/attach")),
    ("chrome_browser_attach", re.compile(r"/v1/sessions/[^/]+/resources/chrome_browser/attach")),
    ("dictation", re.compile(r"/v1/dictation/stream")),
    ("factory_updates", re.compile(r"/v1/factory/updates")),
    ("host_tunnel", re.compile(r"/v1/hosts/[^/]+/tunnel")),
    ("runner_tunnel", re.compile(r"/v1/runners/[^/]+/tunnel")),
)
WEBSOCKET_ENDPOINT_NAMES: frozenset[str] = frozenset(name for name, _ in _WEBSOCKET_ENDPOINTS)


def websocket_endpoint_name(route_path: str) -> str | None:
    """Name the WebSocket endpoint serving *route_path*.

    :param route_path: Route path of the upgrade, e.g. ``"/v1/sessions/updates"``.
    :returns: The endpoint name, e.g. ``"sessions_updates"``, or ``None`` for a
        path that is not one of the server's WebSocket endpoints.
    """
    for name, pattern in _WEBSOCKET_ENDPOINTS:
        if pattern.fullmatch(route_path):
            return name
    return None


@dataclass(frozen=True)
class WebSocketUserLimit:
    """Connection limits for each user of one endpoint.

    :param max_connections: Connections a user may hold open at once, e.g.
        ``20``; ``None`` leaves the count unlimited.
    :param connects_per_second: Sustained new connections per second per user,
        e.g. ``1.0``; ``None`` leaves the rate unlimited.
    :param connect_burst: New connections a user may open at once before the
        rate applies, e.g. ``20``. Defaults to one second's worth (at least 1).
    """

    max_connections: int | None = None
    connects_per_second: float | None = None
    connect_burst: int | None = None

    def __post_init__(self) -> None:
        if self.max_connections is not None and self.max_connections < 1:
            raise ValueError("max_connections must be at least 1")
        if self.connects_per_second is not None and not (
            math.isfinite(self.connects_per_second) and self.connects_per_second > 0
        ):
            raise ValueError("connects_per_second must be a finite number greater than 0")
        if self.connect_burst is not None and self.connect_burst < 1:
            raise ValueError("connect_burst must be at least 1")

    @property
    def connect_bucket_size(self) -> int:
        """Token bucket capacity for the connect rate."""
        if self.connect_burst is not None:
            return self.connect_burst
        return max(1, math.ceil(self.connects_per_second or 1))


@dataclass(frozen=True)
class WebSocketMessageLimit:
    """Limits for one endpoint: inbound frames per connection, and connections per user.

    :param max_message_bytes: Largest accepted frame, e.g. ``65536``; ``None``
        leaves size to the server-wide frame cap.
    :param messages_per_second: Sustained frames per second per connection,
        e.g. ``5.0``; ``None`` leaves the rate unlimited.
    :param burst: Frames a connection may send at once before the rate
        applies, e.g. ``20``. Defaults to one second's worth (at least 1).
    :param per_user: Connection limits per user, or ``None`` for none.
    """

    max_message_bytes: int | None = None
    messages_per_second: float | None = None
    burst: int | None = None
    per_user: WebSocketUserLimit | None = None

    def __post_init__(self) -> None:
        if self.max_message_bytes is not None and self.max_message_bytes < 1:
            raise ValueError("max_message_bytes must be at least 1")
        if self.messages_per_second is not None and not (
            math.isfinite(self.messages_per_second) and self.messages_per_second > 0
        ):
            raise ValueError("messages_per_second must be a finite number greater than 0")
        if self.burst is not None and self.burst < 1:
            raise ValueError("burst must be at least 1")

    @property
    def bucket_size(self) -> int:
        """Token bucket capacity for the rate limit."""
        if self.burst is not None:
            return self.burst
        return max(1, math.ceil(self.messages_per_second or 1))


@dataclass(frozen=True)
class WebSocketLimits:
    """Inbound frame limits by endpoint name (see :data:`WEBSOCKET_ENDPOINT_NAMES`).

    :param endpoints: Limit per endpoint name, e.g.
        ``{"sessions_updates": WebSocketMessageLimit(messages_per_second=5)}``.
        Endpoints without an entry are not limited.
    """

    endpoints: Mapping[str, WebSocketMessageLimit] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        unknown = sorted(set(self.endpoints) - WEBSOCKET_ENDPOINT_NAMES)
        if unknown:
            raise ValueError(
                f"unknown WebSocket endpoint(s) {unknown}; "
                f"expected one of {sorted(WEBSOCKET_ENDPOINT_NAMES)}"
            )


NO_WEBSOCKET_LIMITS = WebSocketLimits()
_SECTION_KEYS = frozenset({"websocket"})
_ENDPOINT_KEYS = frozenset({"max_message_bytes", "messages_per_second", "burst", "per_user"})
_USER_KEYS = frozenset({"max_connections", "connects_per_second", "connect_burst"})


def _optional_number(raw: Mapping[str, Any], key: str, cast: type) -> Any:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    if cast is int and value != int(value):
        raise ValueError(f"{key} must be a whole number, got {value!r}")
    return cast(value)


def _reject_unknown_keys(raw: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    """Fail on misspelled keys, which would otherwise leave a limit silently off."""
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise ValueError(f"unknown key(s) {unknown} in {where}; expected {sorted(allowed)}")


def _user_limit_from_config(endpoint: Mapping[str, Any], where: str) -> WebSocketUserLimit | None:
    """Parse an endpoint's ``per_user`` block; ``None`` when absent or empty."""
    if "per_user" not in endpoint:
        return None
    raw = endpoint["per_user"]
    where = f"{where}.per_user"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} must be a mapping")
    _reject_unknown_keys(raw, _USER_KEYS, where)
    if raw.get("connect_burst") is not None and raw.get("connects_per_second") is None:
        raise ValueError(f"{where}.connect_burst needs connects_per_second")
    limit = WebSocketUserLimit(
        max_connections=_optional_number(raw, "max_connections", int),
        connects_per_second=_optional_number(raw, "connects_per_second", float),
        connect_burst=_optional_number(raw, "connect_burst", int),
    )
    return None if limit == WebSocketUserLimit() else limit


def websocket_limits_from_config(config: Mapping[str, Any]) -> WebSocketLimits:
    """Parse ``traffic_limits.websocket`` from a server config.

    :param config: The whole server config mapping.
    :returns: The configured limits, or :data:`NO_WEBSOCKET_LIMITS` when the
        block is absent.
    :raises ValueError: If the block is malformed, names an unknown endpoint or
        key, or sets ``burst`` without ``messages_per_second`` (or
        ``connect_burst`` without ``connects_per_second``).
    """
    section = config.get(TRAFFIC_LIMITS_CONFIG_KEY)
    if section is None:
        return NO_WEBSOCKET_LIMITS
    if not isinstance(section, Mapping):
        raise ValueError(f"{TRAFFIC_LIMITS_CONFIG_KEY} must be a mapping")
    _reject_unknown_keys(section, _SECTION_KEYS, TRAFFIC_LIMITS_CONFIG_KEY)
    raw_endpoints = section.get("websocket")
    if raw_endpoints is None:
        return NO_WEBSOCKET_LIMITS
    if not isinstance(raw_endpoints, Mapping):
        raise ValueError(f"{TRAFFIC_LIMITS_CONFIG_KEY}.websocket must be a mapping")
    endpoints: dict[str, WebSocketMessageLimit] = {}
    for name, raw in raw_endpoints.items():
        where = f"{TRAFFIC_LIMITS_CONFIG_KEY}.websocket.{name}"
        if not isinstance(raw, Mapping):
            raise ValueError(f"{where} must be a mapping")
        _reject_unknown_keys(raw, _ENDPOINT_KEYS, where)
        if raw.get("burst") is not None and raw.get("messages_per_second") is None:
            raise ValueError(f"{where}.burst needs messages_per_second")
        endpoints[str(name)] = WebSocketMessageLimit(
            max_message_bytes=_optional_number(raw, "max_message_bytes", int),
            messages_per_second=_optional_number(raw, "messages_per_second", float),
            burst=_optional_number(raw, "burst", int),
            per_user=_user_limit_from_config(raw, where),
        )
    if not endpoints:
        return NO_WEBSOCKET_LIMITS
    return WebSocketLimits(endpoints=MappingProxyType(endpoints))


def _close_reason(code: str, limit: str, **extra: int) -> str:
    """Compact JSON close reason (RFC 6455 caps reasons at 123 bytes)."""
    return json.dumps({"code": code, "limit": limit, **extra}, separators=(",", ":"))


# Non-ASCII text is measured this many characters at a time (at most 4x this in
# bytes per slice): one slice on the event loop, longer frames in a worker thread
# that stops at the first slice over the limit, so no step holds the GIL for long.
_MEASURE_SLICE_CHARS = 16_384


def _utf8_exceeds(text: str, limit: int) -> bool:
    """Whether *text* is over *limit* UTF-8 bytes, measured slice by slice."""
    total = 0
    for start in range(0, len(text), _MEASURE_SLICE_CHARS):
        total += len(text[start : start + _MEASURE_SLICE_CHARS].encode("utf-8"))
        if total > limit:
            return True
    return False


async def _text_exceeds(text: str, limit: int) -> bool:
    """Whether *text* is over *limit* UTF-8 bytes, without large work on the loop."""
    if text.isascii():  # a flag on the string, so no scan
        return len(text) > limit
    if len(text) <= _MEASURE_SLICE_CHARS:
        return _utf8_exceeds(text, limit)
    return await asyncio.to_thread(_utf8_exceeds, text, limit)


class _ConnectionBudget:
    """Inbound frame accounting for one connection."""

    __slots__ = ("_last", "_limit", "_tokens")

    def __init__(self, limit: WebSocketMessageLimit) -> None:
        self._limit = limit
        self._tokens = float(limit.bucket_size)
        self._last = _monotonic()

    async def refusal(self, message: Message) -> tuple[int, str] | None:
        """Return ``(close_code, reason)`` if *message* breaks a limit, else ``None``."""
        limit = self._limit
        if limit.max_message_bytes is not None:
            text = message.get("text")
            if text is not None:
                # Each character is at least one UTF-8 byte, so an oversized
                # string is refused without encoding it.
                oversized = len(text) > limit.max_message_bytes or (
                    len(text) * 4 > limit.max_message_bytes
                    and await _text_exceeds(text, limit.max_message_bytes)
                )
            else:
                oversized = len(message.get("bytes") or b"") > limit.max_message_bytes
            if oversized:
                return WS_CLOSE_MESSAGE_TOO_BIG, _close_reason(
                    "message_too_big", "ws_message_bytes", max_bytes=limit.max_message_bytes
                )
        rate = limit.messages_per_second
        if rate is not None:
            now = _monotonic()
            self._tokens = min(float(limit.bucket_size), self._tokens + (now - self._last) * rate)
            self._last = now
            if self._tokens < 1.0:
                # A tiny rate makes this division overflow to inf, so cap before ceil.
                refill_s = limit.bucket_size / rate
                retry_after = (
                    _MAX_RETRY_AFTER_S
                    if refill_s >= _MAX_RETRY_AFTER_S
                    else max(1, math.ceil(refill_s))
                )
                return WS_CLOSE_TRY_AGAIN_LATER, _close_reason(
                    "rate_limited", "ws_messages", retry_after_s=retry_after
                )
            self._tokens -= 1.0
        return None


class _UserConnections:
    """Open connections and connect budgets per (endpoint, user) in this process."""

    def __init__(self) -> None:
        self._open: dict[tuple[str, str], int] = {}
        self._buckets: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()

    def admit(self, key: tuple[str, str], limit: WebSocketUserLimit) -> tuple[str, int] | None:
        """Count a new connection for *key*, or return ``(limit name, retry_after_s)``."""
        if limit.max_connections is not None and self._open.get(key, 0) >= limit.max_connections:
            return "ws_connections", _CONNECTION_CAP_RETRY_AFTER_S
        rate = limit.connects_per_second
        if rate is not None:
            now = _monotonic()
            size = float(limit.connect_bucket_size)
            tokens, last = self._buckets.pop(key, (size, now))
            tokens = min(size, tokens + (now - last) * rate)
            if tokens < 1.0:
                self._keep(key, tokens, now)
                # A tiny rate makes this division overflow to inf, so cap before ceil.
                wait_s = (1.0 - tokens) / rate
                retry_after = (
                    _MAX_RETRY_AFTER_S
                    if wait_s >= _MAX_RETRY_AFTER_S
                    else max(1, math.ceil(wait_s))
                )
                return "ws_connects", retry_after
            self._keep(key, tokens - 1.0, now)
        self._open[key] = self._open.get(key, 0) + 1
        return None

    def release(self, key: tuple[str, str]) -> None:
        """Forget one connection that :meth:`admit` counted for *key*."""
        remaining = self._open.get(key, 0) - 1
        if remaining > 0:
            self._open[key] = remaining
        else:
            self._open.pop(key, None)

    def _keep(self, key: tuple[str, str], tokens: float, now: float) -> None:
        self._buckets[key] = (tokens, now)
        if len(self._buckets) > MAX_TRACKED_CONNECT_BUCKETS:
            self._buckets.popitem(last=False)


WebSocketLimitsSource = WebSocketLimits | Callable[[], WebSocketLimits]


class WebSocketMessageLimitsMiddleware:
    """Close WebSocket connections that break their endpoint's limits.

    Pure ASGI, so it costs nothing on HTTP requests or on endpoints without a
    limit. When it closes a connection it sends the close frame itself, hands
    the endpoint a ``websocket.disconnect`` so the handler unwinds as if the
    client had left, and drops anything the handler sends afterwards. A
    connection over a per-user limit is closed as soon as the endpoint accepts
    it, and the endpoint's accept raises :class:`WebSocketDisconnect`.

    :param app: Downstream ASGI app.
    :param limits: The limits, or a callable read once per new connection.
    """

    def __init__(self, app: ASGIApp, limits: WebSocketLimitsSource) -> None:
        self._app = app
        self._limits = limits
        self._users = _UserConnections()
        self._refused_since_log = 0
        self._last_log = -_LOG_INTERVAL_S

    def _note_refused(self, endpoint: str, limit_name: str) -> None:
        self._refused_since_log += 1
        now = _monotonic()
        if now - self._last_log < _LOG_INTERVAL_S:
            return
        count, self._refused_since_log, self._last_log = self._refused_since_log, 0, now
        _logger.warning(
            "Refused %d WebSocket connection(s) over per-user limits since the last report "
            "(latest: endpoint=%s limit=%s)",
            count,
            endpoint,
            limit_name,
            extra=debug_event(
                "websocket_connection_refused", endpoint=endpoint, limit=limit_name, count=count
            ),
        )

    def _resolve(self) -> WebSocketLimits:
        if not callable(self._limits):
            return self._limits
        try:
            return self._limits()
        except Exception:  # a broken limits source must not refuse connections
            _logger.warning("WebSocket limits source failed; not limiting", exc_info=True)
            return NO_WEBSOCKET_LIMITS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "websocket":
            await self._app(scope, receive, send)
            return
        endpoints = self._resolve().endpoints
        endpoint = websocket_endpoint_name(get_route_path(scope)) if endpoints else None
        limit = endpoints.get(endpoint) if endpoint is not None else None
        if endpoint is None or limit is None:
            await self._app(scope, receive, send)
            return

        budget = _ConnectionBudget(limit)
        closed_code: int | None = None
        user_limit = limit.per_user
        counted: tuple[str, str] | None = None
        refused = False

        async def close(reason: str) -> None:
            try:
                await send({"type": "websocket.close", "code": closed_code, "reason": reason})
            except OSError:
                # The transport is already gone; the endpoint still gets its disconnect.
                _logger.debug("WebSocket closed before the limiter's close frame", exc_info=True)

        async def limited_send(message: Message) -> None:
            nonlocal closed_code, counted, refused
            if closed_code is not None:
                return
            if user_limit is not None and message["type"] == "websocket.accept":
                # Endpoints bind the user they authenticated before accepting.
                user = request_user_id()
                if user is not None:
                    key = (endpoint, user)
                    refusal = self._users.admit(key, user_limit)
                    if refusal is None:
                        counted = key
                    else:
                        # Accept first so the client can read the close code and reason.
                        await send(message)
                        closed_code = WS_CLOSE_TRY_AGAIN_LATER
                        limit_name, retry_after = refusal
                        self._note_refused(endpoint, limit_name)
                        await close(
                            _close_reason("rate_limited", limit_name, retry_after_s=retry_after)
                        )
                        # Stop the endpoint before it starts per-connection work, as if
                        # the client had left during the accept.
                        refused = True
                        raise WebSocketDisconnect(code=closed_code)
            await send(message)

        async def limited_receive() -> Message:
            nonlocal closed_code
            if closed_code is not None:
                return {"type": "websocket.disconnect", "code": closed_code}
            message = await receive()
            if message["type"] != "websocket.receive":
                return message
            refusal = await budget.refusal(message)
            if refusal is None:
                return message
            closed_code, reason = refusal
            _logger.warning(
                "Closing WebSocket that exceeded a message limit: endpoint=%s reason=%s",
                endpoint,
                reason,
                extra=debug_event(
                    "websocket_limit_close", endpoint=endpoint, close_code=closed_code
                ),
            )
            await close(reason)
            return {"type": "websocket.disconnect", "code": closed_code}

        try:
            await self._app(scope, limited_receive, limited_send)
        except WebSocketDisconnect:
            if not refused:
                raise
        finally:
            if counted is not None:
                self._users.release(counted)
