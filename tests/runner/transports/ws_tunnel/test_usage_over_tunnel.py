"""A forwarder's own usage reports use the ready runner tunnel, and HTTP otherwise."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from omnigent.runner.transports.ws_tunnel import event_delivery
from omnigent.runner.transports.ws_tunnel.event_delivery import (
    USAGE_USE_HTTP_ERROR,
    RunnerEventDispatcher,
    TunnelEventClient,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    EVENT_USAGE_SEQ_CAPABILITY,
    EventAckFrame,
    EventBatchFrame,
    decode_frame,
)
from tests.budgets import budget

_SESSION = "session-a"
_URL = f"/v1/sessions/{_SESSION}/events"
# The forwarder's two single report shapes and the shape that merges them.
_COST = {"cumulative_cost_usd": 0.25, "policy_cost_usd": 0.3, "model": "claude-opus-4-8"}
_CONTEXT = {"context_tokens": 1200, "input_tokens": 1000, "output_tokens": 200}
_REPORTS = {
    "cost": _COST,
    "context": {**_CONTEXT, "context_window": 200_000},
    "merged": {**_CONTEXT, "context_window": 200_000, **_COST},
}


def _usage(data: dict[str, Any]) -> dict[str, Any]:
    return {"type": "external_session_usage", "data": data}


class _Tunnel:
    """A runner tunnel whose server side answers each usage frame with ``reply``."""

    def __init__(self) -> None:
        self.dispatcher = RunnerEventDispatcher()
        self.frames: list[EventBatchFrame] = []
        self.http_posts: list[dict[str, Any]] = []
        self.reply: Callable[[EventBatchFrame], EventAckFrame | None] = lambda frame: (
            EventAckFrame(frame.id, len(frame.events))
        )

    async def send(self, text: str) -> None:
        frame = decode_frame(text)
        assert isinstance(frame, EventBatchFrame)
        self.frames.append(frame)
        ack = self.reply(frame)
        if ack is not None:
            self.dispatcher.acknowledge(ack)

    def ready(self, *, usage_seq: bool = True) -> None:
        self.dispatcher.ready(
            self.send, capabilities=(EVENT_USAGE_SEQ_CAPABILITY,) if usage_seq else ()
        )

    def client(self, *, usage_session: str | None = _SESSION) -> TunnelEventClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.http_posts.append(json.loads(request.content))
            return httpx.Response(202, json={"queued": False})

        client = TunnelEventClient(
            event_dispatcher=self.dispatcher,
            transport=httpx.MockTransport(handler),
            base_url="http://server",
        )
        client.set_usage_report_session(usage_session)
        return client


async def _post(
    client: TunnelEventClient, data: dict[str, Any], url: str = _URL
) -> httpx.Response:
    return await asyncio.wait_for(client.post(url, json=_usage(data)), timeout=budget(5.0))


@pytest.mark.parametrize("shape", sorted(_REPORTS))
async def test_each_usage_report_shape_goes_over_the_ready_tunnel(shape: str) -> None:
    """The cost post, the context post and a merged post each ride one frame."""
    tunnel = _Tunnel()
    tunnel.ready()
    async with tunnel.client() as client:
        response = await _post(client, _REPORTS[shape])

    assert response.status_code == 202
    assert response.json() == {"queued": False}
    assert tunnel.http_posts == []
    [frame] = tunnel.frames
    assert frame.session_id == _SESSION
    [event] = frame.events
    seq = event["data"].pop("usage_seq")
    assert event == _usage(_REPORTS[shape])
    assert isinstance(seq[0], str) and seq[1] == 1


async def test_reports_are_numbered_in_send_order_on_either_transport() -> None:
    """One epoch and a rising count, so the server can drop a late copy's SET fields."""
    tunnel = _Tunnel()
    tunnel.ready()
    async with tunnel.client() as client:
        await _post(client, _REPORTS["context"])
        tunnel.dispatcher.disconnected()
        await _post(client, _REPORTS["cost"])

    tunnel_seq = tunnel.frames[0].events[0]["data"]["usage_seq"]
    http_seq = tunnel.http_posts[0]["data"]["usage_seq"]
    assert tunnel_seq[0] == http_seq[0]
    assert [tunnel_seq[1], http_seq[1]] == [1, 2]


async def test_server_without_the_capability_keeps_usage_on_http_unchanged() -> None:
    """An older server, or one with the gate off, sees today's body and no frame."""
    tunnel = _Tunnel()
    tunnel.ready(usage_seq=False)
    async with tunnel.client() as client:
        for shape in ("context", "cost"):
            assert (await _post(client, _REPORTS[shape])).status_code == 202

    assert tunnel.frames == []
    assert tunnel.http_posts == [_usage(_REPORTS["context"]), _usage(_REPORTS["cost"])]


async def test_forwarder_that_names_no_session_keeps_usage_on_http() -> None:
    """A forwarder launched without the tunnel opt-in posts usage exactly as today."""
    tunnel = _Tunnel()
    tunnel.ready()
    async with tunnel.client(usage_session=None) as client:
        await _post(client, _REPORTS["merged"])

    assert tunnel.frames == []
    assert tunnel.http_posts == [_usage(_REPORTS["merged"])]


async def test_child_session_usage_never_reaches_the_dispatcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the forwarder's own session is eligible; a child keeps the HTTP checks."""
    tunnel = _Tunnel()
    tunnel.ready()
    submitted: list[str] = []
    original_submit = tunnel.dispatcher.submit

    async def recording_submit(session_id: str, *args: Any, **kwargs: Any) -> EventAckFrame:
        submitted.append(session_id)
        return await original_submit(session_id, *args, **kwargs)

    monkeypatch.setattr(tunnel.dispatcher, "submit", recording_submit)
    async with tunnel.client() as client:
        await _post(client, _REPORTS["cost"], url="/v1/sessions/child-1/events")

    assert submitted == []
    assert tunnel.frames == []
    assert tunnel.http_posts == [_usage(_REPORTS["cost"])]


async def test_tunnel_that_is_not_ready_now_sends_http_at_once() -> None:
    """A report never waits for a reconnect, so the budget check reads it as today."""
    tunnel = _Tunnel()
    tunnel.ready()
    tunnel.dispatcher.disconnected()
    async with tunnel.client() as client:
        await _post(client, _REPORTS["cost"])

    assert tunnel.frames == []
    assert len(tunnel.http_posts) == 1


@pytest.mark.parametrize(
    "ack",
    [
        pytest.param({"error": "busy", "retryable": True}, id="busy"),
        pytest.param({"error": "rate_limited", "retryable": True}, id="rate-limited"),
        pytest.param({"error": "invalid_input", "retryable": False}, id="rejected"),
    ],
)
async def test_unapplied_ack_posts_the_same_report_over_http_without_requeue(
    ack: dict[str, Any],
) -> None:
    """The first unapplied ack hands the same numbered report to HTTP; no tunnel retry."""
    tunnel = _Tunnel()
    tunnel.reply = lambda frame: EventAckFrame(frame.id, 0, ack["error"], ack["retryable"])
    tunnel.ready()
    async with tunnel.client() as client:
        response = await _post(client, _REPORTS["cost"])
        # The next report tries the tunnel again: only use_http pins a session.
        tunnel.reply = lambda frame: EventAckFrame(frame.id, 1)
        await _post(client, _REPORTS["context"])

    assert response.status_code == 202
    assert len(tunnel.frames) == 2
    [http_copy] = tunnel.http_posts
    assert http_copy == tunnel.frames[0].events[0]
    assert client.usage_http_pins == 0


async def test_use_http_pins_the_session_and_never_surfaces_as_an_error() -> None:
    """The caller sees the HTTP 202, so no cost backoff starts, and the pin is counted."""
    tunnel = _Tunnel()
    tunnel.reply = lambda frame: EventAckFrame(frame.id, 0, USAGE_USE_HTTP_ERROR)
    tunnel.ready()
    async with tunnel.client() as client:
        first = await _post(client, _REPORTS["cost"])
        second = await _post(client, _REPORTS["context"])
        pins = client.usage_http_pins

    assert [first.status_code, second.status_code] == [202, 202]
    assert len(tunnel.frames) == 1, "a pinned session skips the tunnel"
    assert len(tunnel.http_posts) == 2
    assert pins == 1


async def test_use_http_pin_expires_so_a_live_gate_change_takes_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate turned off and on again gets the session back without a restart."""
    monkeypatch.setattr(event_delivery, "_USAGE_HTTP_PIN_S", 0.05)
    tunnel = _Tunnel()
    tunnel.reply = lambda frame: EventAckFrame(frame.id, 0, USAGE_USE_HTTP_ERROR)
    tunnel.ready()
    async with tunnel.client() as client:
        await _post(client, _REPORTS["cost"])
        await asyncio.sleep(0.1)
        tunnel.reply = lambda frame: EventAckFrame(frame.id, 1)
        await _post(client, _REPORTS["context"])

    assert len(tunnel.frames) == 2
    assert len(tunnel.http_posts) == 1
    assert client.usage_http_pins == 1


async def test_unacknowledged_frame_falls_back_within_the_bound_then_stays_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A black-holed tunnel costs one bounded wait: the same report goes over HTTP,
    and later reports skip the tunnel until a new ready generation.
    """
    monkeypatch.setattr(event_delivery, "_USAGE_TUNNEL_TIMEOUT_S", 0.05)
    tunnel = _Tunnel()
    tunnel.reply = lambda _frame: None
    tunnel.ready()
    async with tunnel.client() as client:
        started = asyncio.get_running_loop().time()
        response = await _post(client, _REPORTS["cost"])
        elapsed = asyncio.get_running_loop().time() - started
        await _post(client, _REPORTS["context"])
        assert len(tunnel.frames) == 1

        tunnel.reply = lambda frame: EventAckFrame(frame.id, 1)
        tunnel.dispatcher.disconnected()
        tunnel.ready()
        await _post(client, _REPORTS["cost"])

    assert response.status_code == 202
    assert elapsed < budget(1.0)
    assert tunnel.http_posts[0] == tunnel.frames[0].events[0], "same seq on the HTTP copy"
    assert len(tunnel.http_posts) == 2
    assert len(tunnel.frames) == 2, "a new ready generation clears degraded mode"


async def test_http_failure_after_fallback_reaches_the_caller_as_today() -> None:
    """The fallback is a plain HTTP post, so its errors keep their meaning."""
    tunnel = _Tunnel()
    tunnel.reply = lambda frame: EventAckFrame(frame.id, 0, "busy", retryable=True)
    tunnel.ready()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "3"})

    client = TunnelEventClient(
        event_dispatcher=tunnel.dispatcher,
        transport=httpx.MockTransport(handler),
        base_url="http://server",
    )
    client.set_usage_report_session(_SESSION)
    async with client:
        response = await _post(client, _REPORTS["cost"])

    assert response.status_code == 429
    assert response.headers["retry-after"] == "3"


async def test_capability_once_seen_keeps_numbering_after_a_generation_without_it() -> None:
    """A later generation without the capability keeps usage on HTTP, still numbered."""
    tunnel = _Tunnel()
    tunnel.ready()
    async with tunnel.client() as client:
        await _post(client, _REPORTS["cost"])
        tunnel.dispatcher.disconnected()
        tunnel.ready(usage_seq=False)
        await _post(client, _REPORTS["context"])

    assert len(tunnel.frames) == 1
    assert tunnel.http_posts[0]["data"]["usage_seq"][1] == 2


async def test_non_usage_events_keep_their_existing_route() -> None:
    """Statuses still go over HTTP; the usage rule adds no other tunnel traffic."""
    tunnel = _Tunnel()
    tunnel.ready()
    status = {"type": "external_session_status", "data": {"status": "running"}}
    async with tunnel.client() as client:
        await asyncio.wait_for(client.post(_URL, json=status), timeout=budget(5.0))

    assert tunnel.frames == []
    assert tunnel.http_posts == [status]


async def test_usage_frame_carries_the_active_trace_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ingest can continue the runner's trace, as the HTTP instrumentation does."""
    from omnigent.runtime import telemetry

    traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(
        telemetry, "inject_trace_context", lambda carrier: {**carrier, "traceparent": traceparent}
    )
    tunnel = _Tunnel()
    tunnel.ready()
    async with tunnel.client() as client:
        await _post(client, _REPORTS["cost"])

    assert tunnel.frames[0].trace_context == {"traceparent": traceparent}


async def test_usage_frame_has_no_trace_context_with_telemetry_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime import telemetry

    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: False)
    tunnel = _Tunnel()
    tunnel.ready()
    async with tunnel.client() as client:
        await _post(client, _REPORTS["cost"])

    assert tunnel.frames[0].trace_context is None
