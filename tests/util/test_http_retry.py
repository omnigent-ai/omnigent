"""``Retry-After`` parsing for bounded HTTP retries."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        408,
        429,
        499,
        500,
        502,
        503,
        504,
        httpx.ReadTimeout,
        httpx.ConnectError,
        httpx.RemoteProtocolError,
    ],
)
async def test_transient_get_recovers_without_changing_the_request(
    failure: int | type[httpx.TransportError], monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []
    pause = AsyncMock()
    monkeypatch.setattr(http_retry, "_sleep", pause)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            if isinstance(failure, int):
                return httpx.Response(failure, headers={"Retry-After": "30"})
            raise failure("temporary read failure", request=request)
        return httpx.Response(200, json={"agent_id": "agent"})

    async with httpx.AsyncClient(
        base_url="http://server.test", transport=httpx.MockTransport(respond)
    ) as client:
        response = await http_retry.get_with_transient_retry(
            client, "/session", params={"include_items": "false"}, headers={"X-Test": "keep"}
        )

    assert response.json() == {"agent_id": "agent"}
    assert len(requests) == 2
    assert all(
        request.method == "GET"
        and request.url == requests[0].url
        and request.headers == requests[0].headers
        for request in requests
    )
    pause.assert_awaited_once_with(2.0 if isinstance(failure, int) else 0.5)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 422])
async def test_permanent_get_refusal_stops_immediately(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = AsyncMock(return_value=httpx.Response(status))
    pause = AsyncMock()
    monkeypatch.setattr(http_retry, "_sleep", pause)
    client = SimpleNamespace(get=send)

    response = await http_retry.get_with_transient_retry(client, "/session")

    assert response.status_code == status
    send.assert_awaited_once_with("/session")
    pause.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_failure", [False, True])
async def test_transient_get_exhaustion_retains_the_final_failure(
    transport_failure: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    final_error = httpx.ReadTimeout("last timeout")
    send = AsyncMock(
        side_effect=[
            httpx.Response(503),
            httpx.ConnectError("disconnected"),
            httpx.Response(499),
            final_error if transport_failure else httpx.Response(500),
        ]
    )
    pause = AsyncMock()
    monkeypatch.setattr(http_retry, "_sleep", pause)
    client = SimpleNamespace(get=send)

    if transport_failure:
        with pytest.raises(httpx.ReadTimeout) as caught:
            await http_retry.get_with_transient_retry(client, "/session")
        assert caught.value is final_error
    else:
        response = await http_retry.get_with_transient_retry(client, "/session")
        assert response.status_code == 500
    assert send.await_count == 4
    assert [call.args[0] for call in pause.await_args_list] == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_backoff", [False, True])
async def test_transient_get_cancellation_does_not_send_another_request(
    during_backoff: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = AsyncMock(
        side_effect=[httpx.Response(503)] if during_backoff else asyncio.CancelledError()
    )
    pause = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(http_retry, "_sleep", pause)

    with pytest.raises(asyncio.CancelledError):
        await http_retry.get_with_transient_retry(SimpleNamespace(get=send), "/session")

    assert send.await_count == 1


@pytest.mark.asyncio
async def test_transient_get_does_not_retry_a_protocol_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    send = AsyncMock(side_effect=httpx.UnsupportedProtocol("unsupported URL"))
    pause = AsyncMock()
    monkeypatch.setattr(http_retry, "_sleep", pause)

    with pytest.raises(httpx.UnsupportedProtocol):
        await http_retry.get_with_transient_retry(SimpleNamespace(get=send), "/session")

    assert send.await_count == 1
    pause.assert_not_awaited()
