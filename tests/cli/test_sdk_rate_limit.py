"""The CLI's SDK client waits out a server rate limit, then re-sends the request."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from omnigent_client import OmnigentError, RateLimitedError

from omnigent import sdk_rate_limit
from omnigent.cli_auth import open_sdk_client
from omnigent.sdk_rate_limit import RATE_LIMIT_RETRY_BUDGET_S, quiet_context, retry_wait_seconds

_SESSION = "11111111111111111111111111111111"
_BAN_DETAIL = "Execution is temporarily disabled by an administrator."


def _rate_limited(retry_after_s: int | None = None) -> httpx.Response:
    headers = {} if retry_after_s is None else {"retry-after": str(retry_after_s)}
    body = {"error": {"code": "rate_limited", "message": "Too many requests."}}
    return httpx.Response(429, headers=headers, json=body)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the transport's waits instead of sleeping, on a clock they advance."""
    now = [1000.0]
    recorded: list[float] = []

    async def sleep(seconds: float) -> None:
        recorded.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(sdk_rate_limit, "_sleep", sleep)
    monkeypatch.setattr(sdk_rate_limit, "_clock", lambda: now[0])
    return recorded


async def _send_message(handler) -> None:  # type: ignore[no-untyped-def]
    async with open_sdk_client(
        "http://127.0.0.1:9", transport=httpx.MockTransport(handler)
    ) as client:
        message = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
        await client.sessions.post_event(_SESSION, {"type": "message", "data": message})


@pytest.mark.asyncio
async def test_a_rate_limited_send_is_waited_out_then_sent(
    waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        if len(sent) <= 2:
            return _rate_limited(retry_after_s=3)
        return httpx.Response(202, json={"item_id": "item_1"})

    await _send_message(handler)

    # The same message, three times; each wait at least the server's hint.
    assert len(sent) == 3 and len(set(sent)) == 1
    assert len(waits) == 2 and all(3 <= wait <= 3.6 for wait in waits)
    assert capsys.readouterr().err.count("Rate limited by the server; retrying in 4 s.") == 2


@pytest.mark.asyncio
async def test_a_limit_past_the_budget_raises_with_the_servers_wait(
    waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return _rate_limited(retry_after_s=int(RATE_LIMIT_RETRY_BUDGET_S) * 2)

    with pytest.raises(RateLimitedError) as raised:
        await _send_message(handler)

    assert (len(sent), waits) == (1, [])
    assert raised.value.retry_after_s == RATE_LIMIT_RETRY_BUDGET_S * 2
    assert str(raised.value) == "Rate limited by the server; retry in 120 s."
    assert "retrying" not in capsys.readouterr().err


@pytest.mark.asyncio
async def test_waits_stop_at_the_budget(waits: list[float]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _rate_limited()

    with pytest.raises(RateLimitedError):
        await _send_message(handler)

    assert waits and sum(waits) <= RATE_LIMIT_RETRY_BUDGET_S


@pytest.mark.asyncio
async def test_a_ban_is_not_retried(waits: list[float]) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        return httpx.Response(403, json={"detail": _BAN_DETAIL})

    with pytest.raises(OmnigentError) as raised:
        await _send_message(handler)

    assert raised.value.status_code == 403
    assert (len(sent), waits) == (1, [])


@pytest.mark.asyncio
async def test_the_backoff_doubles_across_requests_until_a_success(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    # At the top of its jitter, each wait is its full backoff step.
    monkeypatch.setattr(sdk_rate_limit, "random", SimpleNamespace(random=lambda: 1.0))
    answers = iter(
        [_rate_limited(), _rate_limited(), None, _rate_limited(), _rate_limited(), None]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        answer = next(answers)
        return answer or httpx.Response(202, json={"item_id": "item_1"})

    await _send_message(handler)
    await _send_message(handler)

    assert waits == [1.0, 2.0, 1.0, 2.0]


@pytest.mark.asyncio
async def test_background_work_is_retried_without_telling_the_user(
    waits: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    answers = iter([_rate_limited(retry_after_s=1), None])

    def handler(request: httpx.Request) -> httpx.Response:
        return next(answers) or httpx.Response(202, json={"item_id": "item_1"})

    await asyncio.create_task(_send_message(handler), context=quiet_context())

    assert len(waits) == 1
    assert capsys.readouterr().err == ""


class _StreamingTransport(httpx.AsyncBaseTransport):
    """Streams each request body out without keeping it, as a network transport does."""

    def __init__(self) -> None:
        self.sent = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.sent += 1
        async for _chunk in request.stream:  # type: ignore[union-attr]
            pass
        return _rate_limited(retry_after_s=1)


@pytest.mark.asyncio
async def test_a_streamed_body_that_cant_be_reread_gets_its_429(waits: list[float]) -> None:
    async def chunks():  # type: ignore[no-untyped-def]
        yield b"part"

    inner = _StreamingTransport()
    async with httpx.AsyncClient(
        transport=sdk_rate_limit.RateLimitRetryTransport(inner)
    ) as client:
        response = await client.post("http://127.0.0.1:9/upload", content=chunks())

    assert response.status_code == 429
    assert (inner.sent, waits) == (1, [])


@pytest.mark.parametrize(
    ("headers", "low", "high"),
    [
        ({}, 2.0, 4.0),
        ({"retry-after": "10"}, 10.0, 12.0),
        ({"retry-after": "1"}, 2.0, 4.0),
        ({"retry-after": "600"}, 120.0, 144.0),
    ],
    ids=["no_hint", "hint_above_backoff", "hint_below_backoff", "hint_capped"],
)
def test_a_wait_is_the_longer_of_the_hint_and_the_backoff(
    headers: dict[str, str], low: float, high: float
) -> None:
    response = httpx.Response(429, headers=headers)
    for _ in range(50):
        assert low <= retry_wait_seconds(response, backoff=4.0) <= high
