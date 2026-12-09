"""Per-user request rate limits by traffic class.

Each server process keeps a token bucket per (user, traffic class). A request
that finds its bucket empty gets ``429`` with ``Retry-After`` and
``{"error": {"code": "rate_limited", "message": ..., "limit": {"name": <class>,
"scope": "user", "retry_after_s": N}}}``.

Classes come from :func:`omnigent.server.traffic_shed.traffic_class`, so a
user's scripts and SDK clients (``automated``) and the same user's browser
(``interactive_read`` / ``interactive_write``) draw on separate budgets: a
runaway script can't starve its owner's own web UI. Requests without an
authenticated user, and paths outside ``/v1/``, are not limited here.

The class comes from self-reported headers (``X-Omnigent-Client`` /
``User-Agent``), because a user's browser, scripts and runners share the same
credentials. So these budgets contain honest and accidental floods, not a
client that lies about what it is: one claiming to be a browser or a runner
draws on that class's budget instead. Use bans for deliberate abuse. Budgets
are per server process, so with N workers or replicas a user's ceiling is N
times the configured rate.

Nothing is limited unless configured. In the server config::

    rate_limits:
      per_user:
        automated: {requests_per_second: 5, burst: 20}
        background: {requests_per_second: 1, burst: 5}

Embedders may instead pass ``create_app(rate_limits=...)`` a :class:`RateLimits`
or a zero-arg callable returning one; a callable is read on every request, so
keep it cheap.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.debug_logging import debug_event, request_user_id
from omnigent.server.traffic_shed import TRAFFIC_CLASSES, traffic_class

_logger = logging.getLogger(__name__)

#: Server config key holding the rate-limits block.
RATE_LIMITS_CONFIG_KEY = "rate_limits"
# Buckets kept per process; the least recently used are dropped past this.
MAX_TRACKED_BUCKETS = 50_000
_MAX_RETRY_AFTER_S = 60
_LOG_INTERVAL_S = 10.0
# This module's clock, patchable in tests without freezing the event loop's.
_monotonic = time.monotonic


@dataclass(frozen=True)
class ClassRateLimit:
    """A per-user budget for one traffic class.

    :param requests_per_second: Sustained requests per second per user, e.g. ``5.0``.
    :param burst: Requests a user may make at once before the rate applies,
        e.g. ``20``. Defaults to one second's worth (at least 1).
    """

    requests_per_second: float
    burst: int | None = None

    def __post_init__(self) -> None:
        if not (math.isfinite(self.requests_per_second) and self.requests_per_second > 0):
            raise ValueError("requests_per_second must be a finite number greater than 0")
        if self.burst is not None and self.burst < 1:
            raise ValueError("burst must be at least 1")

    @property
    def bucket_size(self) -> int:
        """Token bucket capacity."""
        if self.burst is not None:
            return self.burst
        return max(1, math.ceil(self.requests_per_second))


@dataclass(frozen=True)
class RateLimits:
    """Per-user budgets by traffic class (see :data:`TRAFFIC_CLASSES`).

    :param per_user: Budget per class name, e.g.
        ``{"automated": ClassRateLimit(requests_per_second=5, burst=20)}``.
        Classes without an entry are not limited.
    """

    per_user: Mapping[str, ClassRateLimit] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        unknown = sorted(set(self.per_user) - set(TRAFFIC_CLASSES))
        if unknown:
            raise ValueError(f"unknown traffic class(es) {unknown}; expected {TRAFFIC_CLASSES}")


NO_RATE_LIMITS = RateLimits()

RateLimitsSource = RateLimits | Callable[[], RateLimits]

_SECTION_KEYS = frozenset({"per_user"})
_CLASS_KEYS = frozenset({"requests_per_second", "burst"})


def _reject_unknown_keys(raw: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    """Fail on misspelled keys, which would otherwise leave a limit silently off."""
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise ValueError(f"unknown key(s) {unknown} in {where}; expected {sorted(allowed)}")


def _number(raw: Mapping[str, Any], key: str, where: str, *, whole: bool) -> Any:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{where}.{key} must be a finite number, got {value!r}")
    if whole and value != int(value):
        raise ValueError(f"{where}.{key} must be a whole number, got {value!r}")
    return int(value) if whole else float(value)


def rate_limits_from_config(config: Mapping[str, Any]) -> RateLimits | None:
    """Parse ``rate_limits`` from a server config.

    :param config: The whole server config mapping.
    :returns: ``None`` when the block is absent (nothing is installed), else the limits.
    :raises ValueError: If the block is malformed, including an explicit null (which
        is how a block whose contents lost their indentation parses), or names an
        unknown class or key.
    """
    if RATE_LIMITS_CONFIG_KEY not in config:
        return None
    section = config[RATE_LIMITS_CONFIG_KEY]
    if not isinstance(section, Mapping):
        raise ValueError(f"{RATE_LIMITS_CONFIG_KEY} must be a mapping")
    _reject_unknown_keys(section, _SECTION_KEYS, RATE_LIMITS_CONFIG_KEY)
    if "per_user" not in section:
        return NO_RATE_LIMITS
    raw_classes = section["per_user"]
    if not isinstance(raw_classes, Mapping):
        raise ValueError(f"{RATE_LIMITS_CONFIG_KEY}.per_user must be a mapping")
    per_user: dict[str, ClassRateLimit] = {}
    for name, raw in raw_classes.items():
        where = f"{RATE_LIMITS_CONFIG_KEY}.per_user.{name}"
        if not isinstance(raw, Mapping):
            raise ValueError(f"{where} must be a mapping")
        _reject_unknown_keys(raw, _CLASS_KEYS, where)
        rate = _number(raw, "requests_per_second", where, whole=False)
        if rate is None:
            raise ValueError(f"{where}.requests_per_second is required")
        per_user[str(name)] = ClassRateLimit(
            requests_per_second=rate, burst=_number(raw, "burst", where, whole=True)
        )
    return RateLimits(per_user=MappingProxyType(per_user))


class _UserBuckets:
    """Token buckets keyed by (user, class), bounded to :data:`MAX_TRACKED_BUCKETS`."""

    def __init__(self, max_buckets: int = MAX_TRACKED_BUCKETS) -> None:
        self._max = max_buckets
        self._buckets: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()

    def take(self, key: tuple[str, str], limit: ClassRateLimit) -> int | None:
        """Spend one token; return ``None`` if one was available, else a retry hint in s."""
        now = _monotonic()
        capacity = float(limit.bucket_size)
        tokens, last = self._buckets.pop(key, (capacity, now))
        tokens = min(capacity, tokens + (now - last) * limit.requests_per_second)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now)
            while len(self._buckets) > self._max:
                self._buckets.popitem(last=False)
            return None
        self._buckets[key] = (tokens, now)
        wait_s = (1.0 - tokens) / limit.requests_per_second
        return _MAX_RETRY_AFTER_S if wait_s >= _MAX_RETRY_AFTER_S else max(1, math.ceil(wait_s))


class PerUserRateLimitMiddleware:
    """Answer 429 to a user who has spent their budget for a request's traffic class.

    Runs inside the request-metrics middleware, which has already resolved the
    authenticated user, so it adds no authentication work and its 429s are
    counted like any other response.

    :param app: Downstream ASGI app.
    :param source: The limits, or a callable read on every request.
    """

    def __init__(self, app: ASGIApp, source: RateLimitsSource) -> None:
        self._app = app
        self._source = source
        self._buckets = _UserBuckets()
        self._limited_since_log: dict[str, int] = {}
        self._last_log: dict[str, float] = {}

    def _limits(self) -> RateLimits:
        if not callable(self._source):
            return self._source
        try:
            return self._source()
        except Exception:  # a broken source must not refuse requests
            _logger.warning("rate limits source failed; not limiting", exc_info=True)
            return NO_RATE_LIMITS

    def _note_limited(self, traffic: str) -> None:
        self._limited_since_log[traffic] = self._limited_since_log.get(traffic, 0) + 1
        now = _monotonic()
        if now - self._last_log.get(traffic, -_LOG_INTERVAL_S) < _LOG_INTERVAL_S:
            return
        count = self._limited_since_log.pop(traffic)
        self._last_log[traffic] = now
        _logger.warning(
            "Rate limited %d %s request(s) since the last report",
            count,
            traffic,
            extra=debug_event("rate_limited", traffic_class=traffic, count=count),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        per_user = self._limits().per_user
        traffic = traffic_class(scope) if per_user else None
        limit = per_user.get(traffic) if traffic is not None else None
        user = request_user_id() if limit is not None else None
        if limit is None or user is None:
            await self._app(scope, receive, send)
            return
        retry_after = self._buckets.take((user, traffic), limit)  # type: ignore[arg-type]
        if retry_after is None:
            await self._app(scope, receive, send)
            return
        self._note_limited(traffic)  # type: ignore[arg-type]
        body = json.dumps(
            {
                "error": {
                    "code": "rate_limited",
                    "message": (
                        f"Too many {traffic} requests from this user; retry in {retry_after} s."
                    ),
                    "limit": {"name": traffic, "scope": "user", "retry_after_s": retry_after},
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
