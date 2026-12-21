"""The CLI's SDK client waits out a server rate limit, then re-sends the request."""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from omnigent_client import OmnigentError, RateLimitedError

from omnigent import sdk_rate_limit
from omnigent.cli_auth import open_sdk_client
from omnigent.sdk_rate_limit import RATE_LIMIT_RETRY_BUDGET_S, quiet_context
from omnigent.util import http_retry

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
    monkeypatch.setattr(http_retry, "random", SimpleNamespace(random=lambda: 1.0))
    answers = iter([_rate_limited(), _rate_limited(), None, _rate_limited(), None])

    def handler(request: httpx.Request) -> httpx.Response:
        return next(answers) or httpx.Response(202, json={"item_id": "item_1"})

    message = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    async with open_sdk_client(
        "http://127.0.0.1:9", transport=httpx.MockTransport(handler)
    ) as client:
        await client.sessions.post_event(_SESSION, {"type": "message", "data": message})
        await client.sessions.post_event(_SESSION, {"type": "message", "data": message})

    # The first send's success resets the backoff the second send starts from.
    assert waits == [1.0, 2.0, 1.0]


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


_ROW = {"id": "5f0f4a3f7b0c4c05a6c81e2b6d5c0a11", "agent_id": "ag_1", "status": "idle"}
_NATIVE_HARNESSES = [
    "antigravity",
    "claude",
    "codex",
    "cursor",
    "devin",
    "goose",
    "hermes",
    "kimi",
    "kiro",
    "opencode",
    "pi",
    "qwen",
]


@pytest.fixture
def list_server() -> Iterator[SimpleNamespace]:
    """A stand-in server whose first session list is rate limited."""
    state = SimpleNamespace(lists=0, url="")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/v1/sessions":
                state.lists += 1
                if state.lists == 1:
                    self._reply(429, {"error": {"code": "rate_limited", "message": "slow down"}})
                else:
                    row = {**_ROW, "created_at": 1, "updated_at": 1}
                    self._reply(200, {"data": [row], "has_more": False})
            elif path == "/v1/me":
                self._reply(200, {"id": "user_1"})
            else:
                self._reply(404, {"error": {"code": "not_found", "message": path}})

        def _reply(self, status: int, body: dict[str, object]) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            if status == 429:
                self.send_header("retry-after", "1")
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


async def _list_first(client, **_: object) -> str:  # type: ignore[no-untyped-def]
    """Stands in for the interactive picker: list once and take the first session."""
    return (await client.sessions.list(limit=10, visibility="mine"))[0].id


@pytest.mark.parametrize("harness", _NATIVE_HARNESSES)
def test_a_native_resume_picker_waits_out_a_rate_limited_list(
    harness: str, list_server: SimpleNamespace, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import identity
    from omnigent.repl import _resume_picker

    monkeypatch.setattr(_resume_picker, "pick_conversation_by_wrapper_label_from_sdk", _list_first)
    monkeypatch.setattr(identity, "load_host_identity_if_present", lambda *a, **k: None)
    module = importlib.import_module(f"omnigent.harnesses.{harness}_native.main")

    chosen = module._resolve_session_id_for_resume(
        base_url=list_server.url, headers={}, session_id=None, resume_picker=True
    )

    assert chosen == _ROW["id"]
    assert (list_server.lists, len(waits)) == (2, 1)


def test_the_cross_agent_resume_picker_waits_out_a_rate_limited_list(
    list_server: SimpleNamespace, waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent import chat, resume_dispatch
    from omnigent.repl import _resume_picker

    monkeypatch.setattr(_resume_picker, "pick_conversation_cross_agent_from_sdk", _list_first)
    monkeypatch.setattr(chat, "_remote_headers", lambda **_: {})

    chosen = resume_dispatch._pick_conversation_for_resume(server=list_server.url)

    assert chosen == _ROW["id"]
    assert (list_server.lists, len(waits)) == (2, 1)


def _transient_client(handler, monkeypatch: pytest.MonkeyPatch, *, on: bool) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    if on:
        monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
    else:
        monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    transport = sdk_rate_limit.RateLimitRetryTransport(httpx.MockTransport(handler))
    return httpx.AsyncClient(base_url="http://omnigent.test", transport=transport)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 503, 504])
async def test_with_the_feature_a_read_rides_out_a_gateway_error(
    waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    answers = iter([status, status, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(answers), json={})

    async with _transient_client(handler, monkeypatch, on=True) as client:
        response = await client.get(f"/v1/sessions/{_SESSION}")

    assert response.status_code == 200
    assert len(waits) == 2
    err = capsys.readouterr().err
    assert err.count(f"Server temporarily unavailable ({status}); retrying in") == 2


@pytest.mark.asyncio
async def test_with_the_feature_a_reset_read_is_sent_again(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            raise httpx.RemoteProtocolError("Server disconnected", request=request)
        return httpx.Response(200, json={})

    async with _transient_client(handler, monkeypatch, on=True) as client:
        response = await client.get(f"/v1/sessions/{_SESSION}")

    assert (response.status_code, len(sent), len(waits)) == (200, 2, 1)


@pytest.mark.asyncio
async def test_with_the_feature_an_unkeyed_post_is_never_resent_after_a_gateway_error(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if request.url.path.endswith("/reset"):
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(502, json={})

    async with _transient_client(handler, monkeypatch, on=True) as client:
        response = await client.post(f"/v1/sessions/{_SESSION}/events", json={})
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/reset", json={})

    # The 502 and the timed-out POST may have been taken: neither is sent again.
    assert (response.status_code, len(sent), waits) == (502, 2, [])


@pytest.mark.asyncio
async def test_with_the_feature_a_connect_failure_is_retried_for_any_method(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(202, json={})

    async with _transient_client(handler, monkeypatch, on=True) as client:
        response = await client.post(f"/v1/sessions/{_SESSION}/events", json={})

    assert (response.status_code, len(sent), len(waits)) == (202, 2, 1)


@pytest.mark.asyncio
async def test_with_the_feature_a_lasting_outage_stops_at_the_budget(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with _transient_client(handler, monkeypatch, on=True) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(f"/v1/sessions/{_SESSION}")

    assert waits and sum(waits) <= RATE_LIMIT_RETRY_BUDGET_S


@pytest.mark.asyncio
async def test_without_the_feature_a_gateway_error_and_a_reset_fail_at_once(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if request.url.path.endswith("/reset"):
            raise httpx.RemoteProtocolError("Server disconnected", request=request)
        return httpx.Response(503, json={})

    async with _transient_client(handler, monkeypatch, on=False) as client:
        response = await client.get(f"/v1/sessions/{_SESSION}")
        with pytest.raises(httpx.RemoteProtocolError):
            await client.get("/reset")

    assert (response.status_code, len(sent), waits) == (503, 2, [])


@pytest.mark.asyncio
async def test_with_the_feature_a_refused_local_server_fails_at_once(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    # No server listening on this machine isn't a rollout blip: fail fast as without it.
    monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    transport = sdk_rate_limit.RateLimitRetryTransport(httpx.MockTransport(handler))
    async with httpx.AsyncClient(base_url="http://127.0.0.1:1", transport=transport) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(f"/v1/sessions/{_SESSION}")

    assert waits == []


@pytest.mark.asyncio
async def test_the_feature_applies_to_a_client_built_before_it_was_turned_on(
    waits: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([500, 403, 502, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(answers), json={})

    async with _transient_client(handler, monkeypatch, on=False) as client:
        monkeypatch.setenv("OMNIGENT_FEATURES", "transient_error_retries")
        # A 500 and a ban still pass straight through; the 502 is ridden out.
        statuses = [(await client.get("/v1/x")).status_code for _ in range(3)]

    assert (statuses, len(waits)) == ([500, 403, 200], 1)
