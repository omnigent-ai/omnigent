"""Shed whole classes of traffic, lowest priority first, during an incident.

Every ``/v1/`` request and WebSocket falls into one class, highest priority first:

1. ``control``: runner and host tunnels, and any request from a runner, host or
   harness process (transcript events, policy and elicitation hooks).
2. ``interactive_write``: writes from people's clients (web, desktop, mobile,
   CLI), such as messages, session creation and approvals.
3. ``interactive_read``: reads from people's clients.
4. ``automated``: SDKs, scripts, Slack and clients that don't identify themselves.
5. ``background``: searches and child-session tree reads from people's clients.

Session hooks, policy checks, elicitations and runner endpoints are always
``control``, whatever client sends them.

A request in a shed class is answered before authentication or any route work:
HTTP gets ``429`` with ``Retry-After`` and
``{"error": {"code": "load_shed", "message": ..., "limit": {"name": <class>,
"scope": "class", "retry_after_s": N}}}``; a WebSocket is accepted and closed
with ``1013`` and the JSON reason ``{"code":"load_shed","limit":<class>,
"retry_after_s":N}``. Shedding applies to new requests and new WebSockets; a
WebSocket already open stays up until it reconnects. The client surface comes
from self-reported headers, so this is an availability tool, not access control.
Omnigent components older than their component User-Agents send a bare HTTP
library User-Agent with ``Origin: omnigent://internal`` and count as ``control``.

Nothing is shed unless configured. In the server config::

    traffic_shed:
      classes: [background]         # shed from startup
      override_file: /path/to/shed  # optional: one class per line, re-read on change
      retry_after_s: 30             # optional: the hint for every class; by default
                                    # 10 for the interactive classes, 30 for the rest

An operator can shed at runtime by writing class names to the override file
(checked at most once a second) and stop by emptying it. Embedders may instead
pass ``create_app(traffic_shed=...)`` a :class:`TrafficShedPolicy` or a zero-arg
callable returning one; a callable is read on every request, so keep it cheap.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from starlette._utils import get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.debug_logging import debug_event
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.telemetry.surface import resolve_client_surface

_logger = logging.getLogger(__name__)

#: Server config key holding the load-shedding block.
TRAFFIC_SHED_CONFIG_KEY = "traffic_shed"

#: Traffic classes, highest priority first.
TRAFFIC_CLASSES: tuple[str, ...] = (
    "control",
    "interactive_write",
    "interactive_read",
    "automated",
    "background",
)

WS_CLOSE_TRY_AGAIN_LATER = 1013
DEFAULT_RETRY_AFTER_S = 30
#: Default hint for people's interactive traffic. A user action waits out about a
#: minute, so this leaves it several tries, the last soon after a shed lifts.
DEFAULT_INTERACTIVE_RETRY_AFTER_S = 10
_INTERACTIVE_CLASSES = frozenset({"interactive_write", "interactive_read"})
_MAX_RETRY_AFTER_S = 3600
# Seconds between checks of an override file, and between shed log lines per class.
_OVERRIDE_CHECK_INTERVAL_S = 1.0
# Larger override files are refused, so reading and parsing one stays small.
_MAX_OVERRIDE_BYTES = 4096
# Longer queries are classified as searches without parsing them.
_MAX_CLASSIFIED_QUERY_BYTES = 4096
_LOG_INTERVAL_S = 10.0

# This module's clock, patchable in tests without freezing the event loop's.
_monotonic = time.monotonic

_EXEMPT_PATHS = frozenset({"/v1/info"})
_TUNNEL_PATH = re.compile(r"/v1/(?:hosts|runners)/[^/]+/tunnel")
# Calls a running session's harness and runner make, whatever client sends them.
_CONTROL_PATH = re.compile(
    r"/v1/(?:runners/.+|sessions/[^/]+/(?:hooks|policies|elicitations)(?:/.*)?)"
)
_CHILD_SESSIONS_PATH = re.compile(r"/v1/sessions/[^/]+/child_sessions")
_COMPONENT_SURFACES = frozenset({"runner", "host", "harness"})
# What a bare HTTP-library User-Agent (or none) resolves to.
_UNIDENTIFIED_SURFACES = frozenset({"script", "unknown"})
_PEOPLE_SURFACES = frozenset({"web", "desktop", "ios", "android", "mobile", "cli"})
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _client_headers(scope: Scope) -> dict[str, str]:
    """The headers that identify the client, lower-cased."""
    headers: dict[str, str] = {}
    for name, value in scope.get("headers") or ():
        if name in (b"user-agent", b"x-omnigent-client", b"origin"):
            headers[name.decode("latin-1")] = value.decode("latin-1")
    return headers


def _is_search(query_string: bytes) -> bool:
    """Whether a session-list query is a search, as the route reads it (last value, non-empty)."""
    # Skip decoding a query that can't name the parameter, even percent-encoded.
    if b"search" not in query_string and b"%" not in query_string:
        return False
    # Bound the parse; a session list with an over-long query counts as a search.
    if len(query_string) > _MAX_CLASSIFIED_QUERY_BYTES:
        return True
    values = [
        value
        for name, value in parse_qsl(query_string.decode("latin-1"), keep_blank_values=True)
        if name == "search_query"
    ]
    return bool(values and values[-1])


def traffic_class(scope: Scope) -> str | None:
    """Return the traffic class of an HTTP or WebSocket scope.

    :param scope: ASGI scope of the request.
    :returns: One of :data:`TRAFFIC_CLASSES`, or ``None`` for requests that are
        never shed (anything outside ``/v1/``, and ``/v1/info``).
    """
    path = get_route_path(scope)
    if not path.startswith("/v1/") or path in _EXEMPT_PATHS:
        return None
    if _CONTROL_PATH.fullmatch(path) or (
        scope["type"] == "websocket" and _TUNNEL_PATH.fullmatch(path)
    ):
        return "control"
    headers = _client_headers(scope)
    surface = resolve_client_surface(headers)
    if surface in _COMPONENT_SURFACES or (
        # Components older than their component User-Agents send a bare HTTP-library
        # User-Agent with the internal Origin. The SDK sends that Origin too, but names itself.
        surface in _UNIDENTIFIED_SURFACES and headers.get("origin") == OMNIGENT_INTERNAL_WS_ORIGIN
    ):
        return "control"
    if surface not in _PEOPLE_SURFACES:
        return "automated"
    if scope["type"] == "http" and scope.get("method", "GET") not in _READ_METHODS:
        return "interactive_write"
    if (path == "/v1/sessions" and _is_search(scope.get("query_string", b""))) or (
        _CHILD_SESSIONS_PATH.fullmatch(path)
    ):
        return "background"
    return "interactive_read"


@dataclass(frozen=True)
class TrafficShedPolicy:
    """Which traffic classes to shed, and how long shed clients should wait.

    :param classes: Class names from :data:`TRAFFIC_CLASSES` to shed, e.g.
        ``frozenset({"background", "automated"})``.
    :param retry_after_s: ``Retry-After`` seconds sent with every shed response.
        ``None`` sends :data:`DEFAULT_INTERACTIVE_RETRY_AFTER_S` for the interactive
        classes and :data:`DEFAULT_RETRY_AFTER_S` for the rest.
    """

    classes: frozenset[str] = frozenset()
    retry_after_s: int | None = None

    def __post_init__(self) -> None:
        unknown = sorted(self.classes - set(TRAFFIC_CLASSES))
        if unknown:
            raise ValueError(f"unknown traffic class(es) {unknown}; expected {TRAFFIC_CLASSES}")
        if self.retry_after_s is not None and not 1 <= self.retry_after_s <= _MAX_RETRY_AFTER_S:
            raise ValueError(f"retry_after_s must be between 1 and {_MAX_RETRY_AFTER_S}")

    def retry_after_for(self, traffic: str) -> int:
        """``Retry-After`` seconds for a shed request of class ``traffic``."""
        if self.retry_after_s is not None:
            return self.retry_after_s
        if traffic in _INTERACTIVE_CLASSES:
            return DEFAULT_INTERACTIVE_RETRY_AFTER_S
        return DEFAULT_RETRY_AFTER_S


NO_SHEDDING = TrafficShedPolicy()

TrafficShedSource = TrafficShedPolicy | Callable[[], TrafficShedPolicy]


class _OverrideFileSource:
    """Static classes plus the classes named in an operator-edited file.

    The file holds one class per line (``#`` starts a comment). It is checked at
    most once per :data:`_OVERRIDE_CHECK_INTERVAL_S` and re-read only when its
    modification time changes; a missing file sheds only the static classes.

    Calling the source returns the last loaded policy and does no I/O. The request
    that finds a check due awaits :meth:`refresh`, which stats and reads the file in
    a worker thread; one check runs at a time, and it publishes its result from
    that thread, so a cancelled request can't leave a second check racing it.
    """

    def __init__(self, base: TrafficShedPolicy, path: Path) -> None:
        self._base = base
        self._path = path
        self._policy = base
        self._mtime_ns: int | None = None
        self._next_check = 0.0
        self._checking = False

    def __call__(self) -> TrafficShedPolicy:
        return self._policy

    def refresh_due(self) -> bool:
        """Whether a file check is due and none is running."""
        return not self._checking and _monotonic() >= self._next_check

    async def refresh(self) -> None:
        """Check the file off the event loop if a check is due."""
        if not self.refresh_due():
            return
        self._checking = True
        self._next_check = _monotonic() + _OVERRIDE_CHECK_INTERVAL_S
        await asyncio.to_thread(self._check)

    def _check(self) -> None:
        try:
            self._load()
        except Exception:  # a broken check keeps the last policy
            _logger.warning("traffic shed override check failed: %s", self._path, exc_info=True)
        finally:
            self._checking = False

    def _load(self) -> None:
        try:
            mtime_ns = self._path.stat().st_mtime_ns
        except FileNotFoundError:
            self._mtime_ns = None
            self._policy = self._base
            return
        except OSError:
            _logger.warning("traffic shed override file unreadable: %s", self._path, exc_info=True)
            return
        if mtime_ns != self._mtime_ns:
            policy = self._read()
            # An unreadable revision is retried at the next check.
            if policy is not None:
                self._mtime_ns = mtime_ns
                self._policy = policy

    def _read(self) -> TrafficShedPolicy | None:
        try:
            with self._path.open("rb") as file:
                data = file.read(_MAX_OVERRIDE_BYTES + 1)
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            _logger.warning("traffic shed override file unreadable: %s", self._path, exc_info=True)
            return None
        if len(data) > _MAX_OVERRIDE_BYTES:
            _logger.warning(
                "traffic shed override file %s is over %d bytes; keeping the last policy",
                self._path,
                _MAX_OVERRIDE_BYTES,
            )
            return None
        named = {line.split("#", 1)[0].strip().lower() for line in text.splitlines()}
        named.discard("")
        unknown = sorted(named - set(TRAFFIC_CLASSES))
        if unknown:
            _logger.warning(
                "traffic shed override file %s names unknown classes %s; ignoring them",
                self._path,
                unknown,
            )
        classes = self._base.classes | (named & set(TRAFFIC_CLASSES))
        _logger.log(
            logging.WARNING if classes else logging.INFO,
            "Traffic shedding now: %s",
            sorted(classes) or "nothing",
            extra=debug_event("traffic_shed_changed", classes=",".join(sorted(classes))),
        )
        return TrafficShedPolicy(
            classes=frozenset(classes), retry_after_s=self._base.retry_after_s
        )


def traffic_shed_from_config(config: Mapping[str, Any]) -> TrafficShedSource | None:
    """Parse ``traffic_shed`` from a server config.

    :param config: The whole server config mapping.
    :returns: ``None`` when the block is absent (nothing is installed), else the
        static policy or, with ``override_file``, a callable source.
    :raises ValueError: If the block is malformed, including an explicit null, or
        names an unknown class.
    """
    if TRAFFIC_SHED_CONFIG_KEY not in config:
        return None
    section = config[TRAFFIC_SHED_CONFIG_KEY]
    if not isinstance(section, Mapping):
        raise ValueError(f"{TRAFFIC_SHED_CONFIG_KEY} must be a mapping")
    raw_classes = section.get("classes", [])
    if not isinstance(raw_classes, list) or not all(isinstance(c, str) for c in raw_classes):
        raise ValueError(f"{TRAFFIC_SHED_CONFIG_KEY}.classes must be a list of class names")
    retry_after: int | None = None
    if "retry_after_s" in section:
        retry_after = section["retry_after_s"]
        if isinstance(retry_after, bool) or not isinstance(retry_after, int):
            raise ValueError(f"{TRAFFIC_SHED_CONFIG_KEY}.retry_after_s must be a whole number")
    policy = TrafficShedPolicy(
        classes=frozenset(c.strip().lower() for c in raw_classes), retry_after_s=retry_after
    )
    override_file = section.get("override_file")
    if override_file is None:
        return policy
    if not isinstance(override_file, str) or not override_file.strip():
        raise ValueError(f"{TRAFFIC_SHED_CONFIG_KEY}.override_file must be a path")
    return _OverrideFileSource(policy, Path(override_file).expanduser())


class TrafficShedMiddleware:
    """Answer requests in shed traffic classes before any other work.

    :param app: Downstream ASGI app.
    :param source: The policy, or a callable read on every request.
    """

    def __init__(self, app: ASGIApp, source: TrafficShedSource) -> None:
        self._app = app
        self._source = source
        self._shed_since_log: dict[str, int] = {}
        self._last_log: dict[str, float] = {}

    def _policy(self) -> TrafficShedPolicy:
        if not callable(self._source):
            return self._source
        try:
            return self._source()
        except Exception:  # a broken source must not shed anything
            _logger.warning("traffic shed source failed; not shedding", exc_info=True)
            return NO_SHEDDING

    def _note_shed(self, traffic: str) -> None:
        self._shed_since_log[traffic] = self._shed_since_log.get(traffic, 0) + 1
        now = _monotonic()
        if now - self._last_log.get(traffic, -_LOG_INTERVAL_S) < _LOG_INTERVAL_S:
            return
        count = self._shed_since_log.pop(traffic)
        self._last_log[traffic] = now
        _logger.warning(
            "Shed %d %s request(s) since the last report",
            count,
            traffic,
            extra=debug_event("traffic_shed", traffic_class=traffic, count=count),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        source = self._source
        # Exempt traffic (health, /v1/info) never waits on the file check.
        if (
            isinstance(source, _OverrideFileSource)
            and source.refresh_due()
            and traffic_class(scope) is not None
        ):
            await source.refresh()
        policy = self._policy()
        traffic = traffic_class(scope) if policy.classes else None
        if traffic is None or traffic not in policy.classes:
            await self._app(scope, receive, send)
            return
        self._note_shed(traffic)
        retry_after = policy.retry_after_for(traffic)
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.accept"})
            reason = json.dumps(
                {"code": "load_shed", "limit": traffic, "retry_after_s": retry_after},
                separators=(",", ":"),
            )
            await send(
                {"type": "websocket.close", "code": WS_CLOSE_TRY_AGAIN_LATER, "reason": reason}
            )
            return
        body = json.dumps(
            {
                "error": {
                    "code": "load_shed",
                    "message": (
                        f"The server is shedding {traffic} traffic to stay available; "
                        f"retry in {retry_after} s."
                    ),
                    "limit": {"name": traffic, "scope": "class", "retry_after_s": retry_after},
                }
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"retry-after", str(retry_after).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
