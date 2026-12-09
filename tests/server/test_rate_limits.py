"""Unit tests for per-user request rate limits by traffic class."""

from __future__ import annotations

from types import MappingProxyType

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

import omnigent.server.rate_limits as rate_limits
from omnigent.debug_logging import current_user_id_scope
from omnigent.server.rate_limits import (
    NO_RATE_LIMITS,
    ClassRateLimit,
    PerUserRateLimitMiddleware,
    RateLimits,
    _UserBuckets,
    rate_limits_from_config,
)

BROWSER = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
SDK = "omnigent-client/0.25.0 python-httpx/0.28.1"


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(rate_limits, "_monotonic", fake)
    return fake


def test_config_without_block_installs_nothing() -> None:
    assert rate_limits_from_config({}) is None


def test_config_parses_class_budgets() -> None:
    limits = rate_limits_from_config(
        {
            "rate_limits": {
                "per_user": {
                    "automated": {"requests_per_second": 5, "burst": 20},
                    "background": {"requests_per_second": 0.5},
                }
            }
        }
    )
    assert limits == RateLimits(
        per_user=MappingProxyType(
            {
                "automated": ClassRateLimit(requests_per_second=5.0, burst=20),
                "background": ClassRateLimit(requests_per_second=0.5),
            }
        )
    )
    assert ClassRateLimit(requests_per_second=0.5).bucket_size == 1
    assert ClassRateLimit(requests_per_second=7.5).bucket_size == 8


@pytest.mark.parametrize(
    "block",
    [
        None,
        False,
        [],
        {"per_users": {}},
        {"per_user": None},
        {"per_user": []},
        {"per_user": {"automated": None}},
        {"per_user": {"everything": {"requests_per_second": 1}}},
        {"per_user": {"automated": {"burst": 5}}},
        {"per_user": {"automated": {"requests_per_sec": 5}}},
        {"per_user": {"automated": {"requests_per_second": 0}}},
        {"per_user": {"automated": {"requests_per_second": float("inf")}}},
        {"per_user": {"automated": {"requests_per_second": "5"}}},
        {"per_user": {"automated": {"requests_per_second": 5, "burst": 0}}},
        {"per_user": {"automated": {"requests_per_second": 5, "burst": 2.5}}},
    ],
)
def test_config_rejects_invalid_blocks(block: object) -> None:
    with pytest.raises(ValueError):
        rate_limits_from_config({"rate_limits": block})


def test_bucket_spends_burst_then_refills(clock: _Clock) -> None:
    buckets = _UserBuckets()
    limit = ClassRateLimit(requests_per_second=2, burst=3)
    key = ("alice@example.com", "automated")
    assert [buckets.take(key, limit) for _ in range(3)] == [None, None, None]
    assert buckets.take(key, limit) == 1
    clock.now += 0.4  # 0.8 tokens: still short
    assert buckets.take(key, limit) == 1
    clock.now += 0.1  # 1.0 token
    assert buckets.take(key, limit) is None
    clock.now += 60  # refill stops at the burst
    assert [buckets.take(key, limit) for _ in range(4)] == [None, None, None, 1]


def test_bucket_caps_the_retry_hint(clock: _Clock) -> None:
    buckets = _UserBuckets()
    limit = ClassRateLimit(requests_per_second=0.001, burst=1)
    key = ("alice@example.com", "automated")
    assert buckets.take(key, limit) is None
    assert buckets.take(key, limit) == 60


def test_bucket_table_stays_bounded(clock: _Clock) -> None:
    buckets = _UserBuckets(max_buckets=3)
    limit = ClassRateLimit(requests_per_second=1, burst=1)
    for index in range(10):
        buckets.take((f"user{index}@example.com", "automated"), limit)
    assert len(buckets._buckets) == 3


def _client(source: object) -> TestClient:
    async def session(request: Request) -> PlainTextResponse:
        return PlainTextResponse("served")

    app = Starlette(routes=[Route("/v1/sessions/{session_id}", session)])
    inner = PerUserRateLimitMiddleware(app, source)  # type: ignore[arg-type]

    async def bind_user(scope, receive, send):
        # Stands in for the request-metrics middleware, which binds the user.
        headers = dict(scope.get("headers") or [])
        user = headers.get(b"x-user")
        with current_user_id_scope(user.decode() if user else None):
            await inner(scope, receive, send)

    return TestClient(bind_user)


def _get(client: TestClient, user: str | None, user_agent: str) -> object:
    headers = {"User-Agent": user_agent}
    if user is not None:
        headers["X-User"] = user
    return client.get("/v1/sessions/s1", headers=headers)


def test_spent_budget_gets_429_with_retry_after(clock: _Clock) -> None:
    client = _client(
        RateLimits(per_user=MappingProxyType({"automated": ClassRateLimit(1, burst=2)}))
    )
    assert [_get(client, "alice", SDK).status_code for _ in range(2)] == [200, 200]
    limited = _get(client, "alice", SDK)
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "1"
    error = limited.json()["error"]
    assert error["code"] == "rate_limited"
    assert error["limit"] == {"name": "automated", "scope": "user", "retry_after_s": 1}


def test_budgets_are_per_user_and_per_class(clock: _Clock) -> None:
    client = _client(
        RateLimits(per_user=MappingProxyType({"automated": ClassRateLimit(1, burst=1)}))
    )
    assert _get(client, "alice", SDK).status_code == 200
    assert _get(client, "alice", SDK).status_code == 429
    # Alice's browser draws on an unlimited class; another user has their own bucket.
    assert _get(client, "alice", BROWSER).status_code == 200
    assert _get(client, "bob", SDK).status_code == 200


def test_unauthenticated_requests_are_not_limited_here(clock: _Clock) -> None:
    client = _client(
        RateLimits(per_user=MappingProxyType({"automated": ClassRateLimit(1, burst=1)}))
    )
    assert [_get(client, None, SDK).status_code for _ in range(3)] == [200, 200, 200]


def test_callable_source_applies_on_the_next_request(clock: _Clock) -> None:
    current = {"limits": NO_RATE_LIMITS}
    client = _client(lambda: current["limits"])
    assert [_get(client, "alice", SDK).status_code for _ in range(3)] == [200, 200, 200]
    current["limits"] = RateLimits(
        per_user=MappingProxyType({"automated": ClassRateLimit(1, burst=1)})
    )
    assert [_get(client, "alice", SDK).status_code for _ in range(2)] == [200, 429]


def test_failing_source_limits_nothing(clock: _Clock) -> None:
    def broken() -> RateLimits:
        raise RuntimeError("flag service down")

    client = _client(broken)
    assert [_get(client, "alice", SDK).status_code for _ in range(3)] == [200, 200, 200]
