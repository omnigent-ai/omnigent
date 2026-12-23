"""``Retry-After`` parsing for bounded HTTP retries."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from omnigent.util import http_retry

_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_FALLBACK_S = 1.5
_MAX_DELAY_S = 10.0


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        pytest.param(None, _FALLBACK_S, id="missing"),
        pytest.param("3", 3.0, id="seconds"),
        pytest.param("2.5", 2.5, id="fractional-seconds"),
        pytest.param("30", _MAX_DELAY_S, id="seconds-capped"),
        pytest.param("0", _FALLBACK_S, id="zero"),
        pytest.param("-1", _FALLBACK_S, id="negative"),
        pytest.param("nan", _FALLBACK_S, id="nan"),
        pytest.param("inf", _FALLBACK_S, id="infinity"),
        pytest.param("soon", _FALLBACK_S, id="malformed"),
        pytest.param("Thu, 01 Jan 2026 12:00:04 GMT", 4.0, id="http-date"),
        pytest.param("Thu, 01 Jan 2026 12:00:04 -0000", 4.0, id="http-date-naive"),
        pytest.param("Thu, 01 Jan 2026 12:05:00 GMT", _MAX_DELAY_S, id="http-date-capped"),
        pytest.param("Thu, 01 Jan 2026 12:00:00 GMT", _FALLBACK_S, id="http-date-now"),
        pytest.param("Thu, 01 Jan 2026 11:59:00 GMT", _FALLBACK_S, id="http-date-past"),
    ],
)
def test_bounded_retry_after_seconds(
    monkeypatch: pytest.MonkeyPatch,
    header: str | None,
    expected: float,
) -> None:
    """Usable hints are capped; absent, unusable, or non-positive hints fall back."""
    monkeypatch.setattr(http_retry, "datetime", SimpleNamespace(now=lambda tz: _NOW))
    headers = {} if header is None else {"Retry-After": header}
    response = httpx.Response(429, headers=headers)

    delay = http_retry.bounded_retry_after_seconds(
        response, fallback=_FALLBACK_S, max_delay=_MAX_DELAY_S
    )

    assert delay == expected


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, 1.0),
        ("bad", 1.0),
        ("0", 1.0),
        ("nan", 1.0),
        ("0.1", 1.0),
        ("3", 3.5),
        ("Thu, 01 Jan 2026 12:00:04 GMT", 4.5),
        ("10", 10.0),
        ("11", None),
        ("Thu, 01 Jan 2026 12:05:00 GMT", None),
    ],
)
def test_jitter_respects_server_hint_and_wait_limit(
    monkeypatch: pytest.MonkeyPatch,
    header: str | None,
    expected: float | None,
) -> None:
    """The longest jitter never retries early or exceeds the wait budget."""
    monkeypatch.setattr(http_retry, "datetime", SimpleNamespace(now=lambda tz: _NOW))
    monkeypatch.setattr(http_retry.random, "uniform", lambda low, high: high)
    response = httpx.Response(429, headers={} if header is None else {"Retry-After": header})

    assert http_retry.jittered_retry_delay(response, backoff=0.5, max_delay=10.0) == expected


def test_transport_failure_retry_uses_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requests without a response spread their exponential backoff delays."""
    monkeypatch.setattr(http_retry.random, "uniform", lambda low, high: high / 2)

    assert http_retry.jittered_retry_delay(None, backoff=2.0, max_delay=10.0) == 3.0


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        pytest.param(
            '{"code":"rate_limited","limit":"ws_messages","retry_after_s":5}',
            (True, 5.0),
            id="int",
        ),
        pytest.param('{"code":"load_shed","retry_after_s":2.5}', (True, 2.5), id="float"),
        pytest.param('{"code":"rate_limited"}', (True, None), id="no-hint"),
        pytest.param('{"retry_after_s":0}', (True, None), id="zero"),
        pytest.param('{"retry_after_s":true}', (True, None), id="bool"),
        pytest.param('{"code":"rate_limited","retry_after_s":"5"}', (True, None), id="string"),
        pytest.param('{"code":"other"}', (False, None), id="other-code"),
        pytest.param("[5]", (False, None), id="not-an-object"),
        pytest.param("hello timeout", (False, None), id="plain-text"),
        pytest.param(None, (False, None), id="missing"),
    ],
)
def test_rate_limit_close_hint(reason: str | None, expected: tuple[bool, float | None]) -> None:
    """Only the server's JSON rate-limit reason marks a 1013 close as a limit."""
    assert http_retry.rate_limit_close_hint(reason) == expected


@pytest.mark.parametrize(
    ("header", "backoff", "random_value", "expected"),
    [
        pytest.param("6", 1.0, 0.0, 6.0, id="hint-floor"),
        pytest.param("6", 1.0, 1.0, 7.2, id="hint-plus-20-percent"),
        pytest.param("999", 1.0, 0.0, 120.0, id="hint-capped"),
        pytest.param("1", 8.0, 0.0, 4.0, id="backoff-above-a-short-hint"),
        pytest.param(None, 4.0, 0.0, 2.0, id="no-hint-half"),
        pytest.param(None, 4.0, 1.0, 4.0, id="no-hint-full"),
        pytest.param("soon", 4.0, 1.0, 4.0, id="malformed-hint"),
    ],
)
def test_retry_wait_seconds(
    monkeypatch: pytest.MonkeyPatch,
    header: str | None,
    backoff: float,
    random_value: float,
    expected: float,
) -> None:
    """Half to all of the step, but never less than a bounded Retry-After plus up to 20%."""
    monkeypatch.setattr(http_retry.random, "random", lambda: random_value)
    response = httpx.Response(429, headers={} if header is None else {"Retry-After": header})

    assert http_retry.retry_wait_seconds(response, backoff=backoff) == pytest.approx(expected)


def test_retry_wait_seconds_without_a_response_uses_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transport failure has no hint, so only the jittered backoff applies."""
    monkeypatch.setattr(http_retry.random, "random", lambda: 0.5)

    assert http_retry.retry_wait_seconds(None, backoff=2.0) == pytest.approx(1.5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "retry_after", "expected_sleeps", "expected_status"),
    [
        pytest.param([429, 429, 429, 200], "1", [1.0, 1.0, 2.0], 200, id="short-hint"),
        pytest.param(
            [429] * 9, "1", [1.0, 1.0, 2.0, 4.0, 8.0, 16.0, 28.0], 429, id="budget-spent"
        ),
        pytest.param(
            [429] * 7 + [200], "1", [1.0, 1.0, 2.0, 4.0, 8.0, 16.0, 28.0], 200, id="lifts-at-end"
        ),
        pytest.param([429, 200], "90", [], 429, id="hint-past-budget"),
    ],
)
async def test_wait_out_rate_limits(
    monkeypatch: pytest.MonkeyPatch,
    statuses: list[int],
    retry_after: str,
    expected_sleeps: list[float],
    expected_status: int,
) -> None:
    """Resends wait at least the hint as the backoff grows; the last goes as the budget ends."""
    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    now = [0.0]
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(http_retry, "_sleep", _sleep)
    pending = iter(statuses)

    async def _send() -> httpx.Response:
        return httpx.Response(next(pending), headers={"Retry-After": retry_after})

    response = await http_retry.wait_out_rate_limits(_send)

    assert sleeps == expected_sleeps
    assert response.status_code == expected_status


@pytest.mark.asyncio
async def test_wait_out_rate_limits_waits_a_long_hint_in_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Retry-After the budget allows is waited in full, even past the default hint cap."""
    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    now = [0.0]
    sends: list[float] = []

    async def _sleep(delay: float) -> None:
        now[0] += delay

    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(http_retry, "_sleep", _sleep)
    pending = iter([429, 200])

    async def _send() -> httpx.Response:
        sends.append(now[0])
        return httpx.Response(next(pending), headers={"Retry-After": "180"})

    response = await http_retry.wait_out_rate_limits(_send, budget_s=300.0)

    assert sends == [0.0, 180.0]
    assert response.status_code == 200


@pytest.fixture
def virtual_time(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the retry clock and sleep with a fake clock; return the recorded waits."""
    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    now = [0.0]
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(http_retry, "_sleep", _sleep)
    return sleeps


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_wait_out_unavailable_server_sends_again_after_a_transient_status(
    virtual_time: list[float], status: int
) -> None:
    """A rate limit or a gateway error is waited out, with doubling backoff."""
    pending = iter([status, status, status, 200])

    async def _send() -> httpx.Response:
        return httpx.Response(next(pending))

    response = await http_retry.wait_out_unavailable_server(_send, budget_s=300.0)

    assert response.status_code == 200
    assert virtual_time == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 500, 501])
async def test_wait_out_unavailable_server_returns_other_statuses_at_once(
    virtual_time: list[float], status: int
) -> None:
    """A 4xx or an application 5xx would not change on a second send."""
    sends = 0

    async def _send() -> httpx.Response:
        nonlocal sends
        sends += 1
        return httpx.Response(status)

    response = await http_retry.wait_out_unavailable_server(_send, budget_s=300.0)

    assert response.status_code == status and sends == 1 and not virtual_time


@pytest.mark.asyncio
async def test_wait_out_unavailable_server_gives_the_last_response_after_the_budget(
    virtual_time: list[float],
) -> None:
    """A server that stays down is waited on for the budget and no longer."""

    async def _send() -> httpx.Response:
        return httpx.Response(502)

    response = await http_retry.wait_out_unavailable_server(_send, budget_s=100.0)

    assert response.status_code == 502
    assert sum(virtual_time) == pytest.approx(100.0)
    assert max(virtual_time) <= 15.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("connect timed out"),
        httpx.RemoteProtocolError("server disconnected"),
        httpx.ReadError("connection reset"),
    ],
    ids=lambda failure: type(failure).__name__,
)
async def test_wait_out_unavailable_server_sends_again_after_a_dropped_connection(
    virtual_time: list[float], failure: httpx.TransportError
) -> None:
    """A refused or reset connection is waited out, and the next send's answer is returned."""
    failures = [failure]

    async def _send() -> httpx.Response:
        if failures:
            raise failures.pop()
        return httpx.Response(200)

    response = await http_retry.wait_out_unavailable_server(_send, budget_s=300.0)

    assert response.status_code == 200 and len(virtual_time) == 1


@pytest.mark.asyncio
async def test_wait_out_unavailable_server_raises_a_persistent_transport_error(
    virtual_time: list[float],
) -> None:
    """Once the budget is spent the last transport failure reaches the caller."""

    async def _send() -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        await http_retry.wait_out_unavailable_server(_send, budget_s=60.0)

    assert sum(virtual_time) == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_wait_out_unavailable_server_does_not_repeat_a_read_timeout(
    virtual_time: list[float],
) -> None:
    """A read timeout means the server may have taken the request, so it is raised."""

    async def _send() -> httpx.Response:
        raise httpx.ReadTimeout("no response")

    with pytest.raises(httpx.ReadTimeout):
        await http_retry.wait_out_unavailable_server(_send, budget_s=60.0)

    assert not virtual_time


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["504", "reset"])
async def test_wait_out_unavailable_server_does_not_repeat_a_slow_failure(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A gateway cutting a request the server held was not a restart; it is not re-sent."""
    now = [0.0]
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    sends = 0

    async def _send() -> httpx.Response:
        nonlocal sends
        sends += 1
        now[0] += http_retry.QUICK_FAILURE_S + 1
        if outcome == "reset":
            raise httpx.ReadError("connection reset")
        return httpx.Response(504)

    if outcome == "reset":
        with pytest.raises(httpx.ReadError):
            await http_retry.wait_out_unavailable_server(_send, budget_s=300.0)
    else:
        assert (
            await http_retry.wait_out_unavailable_server(_send, budget_s=300.0)
        ).status_code == 504
    assert sends == 1


@pytest.mark.asyncio
async def test_wait_out_rate_limits_leaves_gateway_errors_and_resets_alone(
    virtual_time: list[float],
) -> None:
    """The 429-only helper keeps its contract: a 502 is returned and a reset raised."""

    async def _bad_gateway() -> httpx.Response:
        return httpx.Response(502)

    async def _refused() -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert (await http_retry.wait_out_rate_limits(_bad_gateway)).status_code == 502
    with pytest.raises(httpx.ConnectError):
        await http_retry.wait_out_rate_limits(_refused)
    assert not virtual_time


def test_rate_limit_gate_backs_off_across_requests_until_a_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each 429 doubles one shared backoff up to its cap; only a success restarts it."""
    monkeypatch.setattr(http_retry.random, "random", lambda: 1.0)
    now = [100.0]
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    gate = http_retry.RateLimitGate(base_s=1.0, max_s=8.0)
    limited = httpx.Response(429)

    assert [gate.record_rate_limit(limited) for _ in range(5)] == [1.0, 2.0, 4.0, 8.0, 8.0]
    assert gate.remaining_s() == pytest.approx(8.0)
    now[0] += 8.0
    assert gate.remaining_s() == 0.0
    # Still rate limited: the next 429 keeps the capped step rather than starting over.
    assert gate.record_rate_limit(limited) == 8.0
    gate.reset()
    # After a success the backoff starts over, but a hint is still a floor.
    hinted = httpx.Response(429, headers={"Retry-After": "3"})
    assert gate.record_rate_limit(hinted) == pytest.approx(3.6)
