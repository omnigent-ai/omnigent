"""Per-connection message limits for the server's WebSocket endpoints.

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

Nothing is limited unless configured. Limits are set per endpoint under
``traffic_limits.websocket`` in the server config, for example::

    traffic_limits:
      websocket:
        sessions_updates:
          max_message_bytes: 65536
          messages_per_second: 5
          burst: 20

Embedders may instead pass ``create_app(websocket_limits=...)`` a
:class:`WebSocketLimits` or a callable returning one. A callable is read once
per new connection, so a change applies to new connections without a restart.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent.debug_logging import debug_event

_logger = logging.getLogger(__name__)

#: Server config key holding the traffic limits block.
TRAFFIC_LIMITS_CONFIG_KEY = "traffic_limits"

WS_CLOSE_MESSAGE_TOO_BIG = 1009
WS_CLOSE_TRY_AGAIN_LATER = 1013
# The limiter's clock, patchable in tests without freezing the event loop's.
_monotonic = time.monotonic
# Longest reconnect hint a rate-limit close suggests.
_MAX_RETRY_AFTER_S = 60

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
class WebSocketMessageLimit:
    """Inbound frame limits for every connection to one endpoint.

    :param max_message_bytes: Largest accepted frame, e.g. ``65536``; ``None``
        leaves size to the server-wide frame cap.
    :param messages_per_second: Sustained frames per second per connection,
        e.g. ``5.0``; ``None`` leaves the rate unlimited.
    :param burst: Frames a connection may send at once before the rate
        applies, e.g. ``20``. Defaults to one second's worth (at least 1).
    """

    max_message_bytes: int | None = None
    messages_per_second: float | None = None
    burst: int | None = None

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
_ENDPOINT_KEYS = frozenset({"max_message_bytes", "messages_per_second", "burst"})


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


def websocket_limits_from_config(config: Mapping[str, Any]) -> WebSocketLimits:
    """Parse ``traffic_limits.websocket`` from a server config.

    :param config: The whole server config mapping.
    :returns: The configured limits, or :data:`NO_WEBSOCKET_LIMITS` when the
        block is absent.
    :raises ValueError: If the block is malformed, names an unknown endpoint or
        key, or sets ``burst`` without ``messages_per_second``.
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
        )
    if not endpoints:
        return NO_WEBSOCKET_LIMITS
    return WebSocketLimits(endpoints=MappingProxyType(endpoints))


def _close_reason(code: str, limit: str, **extra: int) -> str:
    """Compact JSON close reason (RFC 6455 caps reasons at 123 bytes)."""
    return json.dumps({"code": code, "limit": limit, **extra}, separators=(",", ":"))


class _ConnectionBudget:
    """Inbound frame accounting for one connection."""

    __slots__ = ("_last", "_limit", "_tokens")

    def __init__(self, limit: WebSocketMessageLimit) -> None:
        self._limit = limit
        self._tokens = float(limit.bucket_size)
        self._last = _monotonic()

    def refusal(self, message: Message) -> tuple[int, str] | None:
        """Return ``(close_code, reason)`` if *message* breaks a limit, else ``None``."""
        limit = self._limit
        if limit.max_message_bytes is not None:
            text = message.get("text")
            if text is not None:
                # Each character is at least one UTF-8 byte, so an oversized
                # string is refused without encoding it.
                oversized = len(text) > limit.max_message_bytes or (
                    len(text) * 4 > limit.max_message_bytes
                    and len(text.encode("utf-8")) > limit.max_message_bytes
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


WebSocketLimitsSource = WebSocketLimits | Callable[[], WebSocketLimits]


class WebSocketMessageLimitsMiddleware:
    """Close WebSocket connections whose inbound frames break their endpoint's limits.

    Pure ASGI, so it costs nothing on HTTP requests or on endpoints without a
    limit. When it closes a connection it sends the close frame itself, hands
    the endpoint a ``websocket.disconnect`` so the handler unwinds as if the
    client had left, and drops anything the handler sends afterwards.

    :param app: Downstream ASGI app.
    :param limits: The limits, or a callable read once per new connection.
    """

    def __init__(self, app: ASGIApp, limits: WebSocketLimitsSource) -> None:
        self._app = app
        self._limits = limits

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
        if limit is None:
            await self._app(scope, receive, send)
            return

        budget = _ConnectionBudget(limit)
        closed_code: int | None = None

        async def limited_send(message: Message) -> None:
            if closed_code is not None:
                return
            await send(message)

        async def limited_receive() -> Message:
            nonlocal closed_code
            if closed_code is not None:
                return {"type": "websocket.disconnect", "code": closed_code}
            message = await receive()
            if message["type"] != "websocket.receive":
                return message
            refusal = budget.refusal(message)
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
            try:
                await send({"type": "websocket.close", "code": closed_code, "reason": reason})
            except OSError:
                # The transport is already gone; the endpoint still gets its disconnect.
                _logger.debug("WebSocket closed before the limiter's close frame", exc_info=True)
            return {"type": "websocket.disconnect", "code": closed_code}

        await self._app(scope, limited_receive, limited_send)
