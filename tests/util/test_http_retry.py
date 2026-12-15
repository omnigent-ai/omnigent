"""``Retry-After`` parsing for bounded HTTP retries."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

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


def _flaky_client(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[int | type[httpx.TransportError]], *, on: bool
) -> tuple[httpx.AsyncClient, list[float], list[str]]:
    """A client whose requests get *outcomes* in turn, on a clock the helper's waits advance.

    :returns: The client, the waits, and each request's method.
    """
    monkeypatch.setattr(http_retry.random, "random", lambda: 0.0)
    if on:
        monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    else:
        monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    now = [0.0]
    sleeps: list[float] = []
    methods: list[str] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    monkeypatch.setattr(http_retry, "_sleep", _sleep)
    pending = iter(outcomes)

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        outcome = next(pending)
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        raise outcome("failed", request=request)

    client = httpx.AsyncClient(
        base_url="http://omnigent.test", transport=httpx.MockTransport(handler)
    )
    return client, sleeps, methods


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [502, 503, 504, httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout],
)
async def test_wait_out_rate_limits_rides_out_a_transient_read_failure(
    monkeypatch: pytest.MonkeyPatch, failure: int | type[httpx.TransportError]
) -> None:
    """With the feature on, a read sends again after a gateway error or reset, as after a 429."""
    client, sleeps, methods = _flaky_client(monkeypatch, [failure, 429, failure, 200], on=True)
    async with client:
        response = await http_retry.wait_out_rate_limits(lambda: client.get("/v1/x"))

    assert response.status_code == 200
    assert (methods, sleeps) == (["GET"] * 4, [0.5, 1.0, 2.0])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [502, httpx.ReadError])
async def test_wait_out_rate_limits_never_resends_an_unkeyed_write(
    monkeypatch: pytest.MonkeyPatch, failure: int | type[httpx.TransportError]
) -> None:
    """A POST whose outcome is unknown goes once, feature on or not; a 429 still goes again."""
    client, sleeps, methods = _flaky_client(monkeypatch, [429, failure, 200], on=True)
    async with client:
        if isinstance(failure, int):
            response = await http_retry.wait_out_rate_limits(lambda: client.post("/v1/x"))
            assert response.status_code == failure
        else:
            with pytest.raises(failure):
                await http_retry.wait_out_rate_limits(lambda: client.post("/v1/x"))

    assert (methods, sleeps) == (["POST", "POST"], [0.5])


@pytest.mark.asyncio
async def test_wait_out_rate_limits_resends_any_write_after_a_connect_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing was sent when the connection failed, so even a POST goes again."""
    client, sleeps, methods = _flaky_client(monkeypatch, [httpx.ConnectError, 200], on=True)
    async with client:
        response = await http_retry.wait_out_rate_limits(lambda: client.post("/v1/x"))

    assert (response.status_code, methods, sleeps) == (200, ["POST", "POST"], [0.5])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [502, httpx.ReadError, httpx.ConnectError])
async def test_wait_out_rate_limits_without_the_feature_fails_at_once(
    monkeypatch: pytest.MonkeyPatch, failure: int | type[httpx.TransportError]
) -> None:
    """With the feature off, only a 429 is waited out, as before."""
    client, sleeps, methods = _flaky_client(monkeypatch, [failure, 200], on=False)
    async with client:
        if isinstance(failure, int):
            response = await http_retry.wait_out_rate_limits(lambda: client.get("/v1/x"))
            assert response.status_code == failure
        else:
            with pytest.raises(failure):
                await http_retry.wait_out_rate_limits(lambda: client.get("/v1/x"))

    assert (methods, sleeps) == (["GET"], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        pytest.param([502, 200], 502, id="502-returned"),
        pytest.param([httpx.ReadError, 200], httpx.ReadError, id="reset-raised"),
        pytest.param([429, 200], 200, id="429-still-retried"),
    ],
)
async def test_wait_out_rate_limits_turned_off_during_the_wait_sends_no_transient_retry(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[int | type[httpx.TransportError]],
    expected: int | type[httpx.TransportError],
) -> None:
    """The feature turned off while waiting stops a transient resend, not a 429's."""
    client, sleeps, methods = _flaky_client(monkeypatch, outcomes, on=True)

    async def _sleep_then_turn_off(delay: float) -> None:
        sleeps.append(delay)
        monkeypatch.delenv("OMNIGENT_FEATURES")

    monkeypatch.setattr(http_retry, "_sleep", _sleep_then_turn_off)
    async with client:
        if isinstance(expected, int):
            response = await http_retry.wait_out_rate_limits(lambda: client.get("/v1/x"))
            assert response.status_code == expected
        else:
            with pytest.raises(expected):
                await http_retry.wait_out_rate_limits(lambda: client.get("/v1/x"))

    assert len(methods) == (2 if expected == 200 else 1)
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_wait_out_rate_limits_raises_the_last_failure_once_the_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reset that outlasts the budget raises, after a last send as the budget ends."""
    client, sleeps, methods = _flaky_client(monkeypatch, [httpx.ReadError] * 9, on=True)
    async with client:
        with pytest.raises(httpx.ReadError):
            await http_retry.wait_out_rate_limits(lambda: client.get("/v1/x"), budget_s=10.0)

    assert (len(methods), sleeps) == (6, [0.5, 1.0, 2.0, 4.0, 2.5])


@pytest.mark.asyncio
async def test_wait_out_rate_limits_gives_up_on_a_failure_that_outlasts_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read timeout longer than the whole budget isn't followed by another send."""
    client, sleeps, methods = _flaky_client(monkeypatch, [httpx.ReadTimeout, 200], on=True)
    clock = http_retry._clock

    async def _send() -> httpx.Response:
        try:
            return await client.get("/v1/x")
        finally:
            monkeypatch.setattr(http_retry, "_clock", lambda: clock() + 20.0)

    async with client:
        with pytest.raises(httpx.ReadTimeout):
            await http_retry.wait_out_rate_limits(_send, budget_s=5.0)

    assert (methods, sleeps) == (["GET"], [])


@pytest.mark.asyncio
async def test_wait_out_rate_limits_does_not_resend_a_failure_without_its_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A response built without a request names no method, so it isn't sent again."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    sends: list[int] = []

    async def _send() -> httpx.Response:
        sends.append(1)
        return httpx.Response(502)

    response = await http_retry.wait_out_rate_limits(_send)

    assert (response.status_code, len(sends)) == (502, 1)


@pytest.mark.asyncio
async def test_wait_out_rate_limits_does_not_resend_after_a_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 502 on the redirected GET doesn't say whether the original POST was taken."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.url.path == "/v1/x":
            return httpx.Response(303, headers={"location": "/v1/y"})
        return httpx.Response(502)

    async with httpx.AsyncClient(
        base_url="http://omnigent.test",
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    ) as client:
        response = await http_retry.wait_out_rate_limits(lambda: client.post("/v1/x"))

    assert (response.status_code, methods) == (502, ["POST", "GET"])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 502])
async def test_wait_out_rate_limits_accepts_a_stand_in_response(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A test double with only a status (no request) comes back as is, sent once."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    sends: list[int] = []
    stand_in = SimpleNamespace(status_code=status)

    async def _send() -> httpx.Response:
        sends.append(1)
        return cast(httpx.Response, stand_in)

    assert await http_retry.wait_out_rate_limits(_send) is stand_in
    assert len(sends) == 1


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
