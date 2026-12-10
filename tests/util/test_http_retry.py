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
