"""Usage tests for Claude-native forwarding."""

from __future__ import annotations

import contextlib
import functools
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native import bridge
from tests._helpers import file_access
from tests._helpers.file_access import count_bytes_read
from tests.harnesses.claude_native.forwarder._support import _ForwarderClock
from tests.harnesses.claude_native.test_claude_native_bridge import (
    _assistant_entry,
    _write_transcript_jsonl,
)


def test_usage_from_status_state_surfaces_cumulative_cost() -> None:
    """
    ``_usage_from_status_state`` surfaces ``total_cost_usd`` as
    ``cumulative_cost_usd`` so the forwarder posts it for native cost tracking.

    Failure means Claude Code's captured cost never reaches the server, so
    native ``session_usage.total_cost_usd`` stays 0.
    """
    state = {
        "context_window_size": 1_000_000,
        "current_usage": {"input_tokens": 6, "output_tokens": 50},
        "total_cost_usd": 0.42,
    }
    result = forwarder._usage_from_status_state(state)
    assert result is not None
    assert result["cumulative_cost_usd"] == 0.42
    # Token fields still flow for the context ring.
    assert result["input_tokens"] == 6
    assert result["output_tokens"] == 50


def test_usage_from_status_state_omits_cost_when_absent() -> None:
    """
    Without ``total_cost_usd`` in state, no ``cumulative_cost_usd`` is emitted.

    Older Claude Code versions (or a statusLine without a cost block) must not
    cause a bogus 0-cost post that would overwrite a real value with SET.
    """
    state = {
        "context_window_size": 1_000_000,
        "current_usage": {"input_tokens": 6, "output_tokens": 50},
    }
    result = forwarder._usage_from_status_state(state)
    assert result is not None
    assert "cumulative_cost_usd" not in result


@pytest.fixture
def otel_exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    """
    Install a fresh TracerProvider with an in-memory exporter for one test.

    Restores the previous provider on teardown so OTel's set-once
    semantics do not leak into later tests in the same process.
    """
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    previous = otel_trace._TRACER_PROVIDER  # type: ignore[attr-defined]
    previous_done = otel_trace._TRACER_PROVIDER_SET_ONCE._done  # type: ignore[attr-defined]
    in_mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(in_mem))
    otel_trace._TRACER_PROVIDER = provider  # type: ignore[attr-defined]
    otel_trace._TRACER_PROVIDER_SET_ONCE._done = True  # type: ignore[attr-defined]
    try:
        yield in_mem
    finally:
        in_mem.clear()
        with contextlib.suppress(Exception):
            provider.shutdown()
        otel_trace._TRACER_PROVIDER = previous  # type: ignore[attr-defined]
        otel_trace._TRACER_PROVIDER_SET_ONCE._done = previous_done  # type: ignore[attr-defined]


def _ok_usage_client() -> httpx.AsyncClient:
    """
    Build a client whose ``POST /events`` always succeeds.

    :returns: Client backed by a mock transport returning ``200``.
    """
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
        base_url="http://omnigent.test",
    )


@pytest.mark.asyncio
async def test_post_session_usage_records_gen_ai_token_attributes(
    otel_exporter: InMemorySpanExporter,
) -> None:
    """
    A native Claude usage post carries the turn's tokens as ``gen_ai.usage.*``.

    A native turn runs to completion in the terminal, so the harness
    executor's ``TurnComplete`` reports no usage and the agent span closes
    without token attributes. This post is where the real counts are known,
    so it must record them or the session's tokens stay invisible to
    MLflow / any OTel backend.
    """
    async with _ok_usage_client() as client:
        await forwarder._post_external_session_usage(
            client,
            session_id="conv_abc123",
            usage={"context_tokens": 1773, "input_tokens": 1523, "output_tokens": 847},
            context_window=200_000,
            token_usage={
                "input_tokens": 1523,
                "output_tokens": 847,
                "cache_read_input_tokens": 200,
                "cache_creation_input_tokens": 50,
            },
        )

    spans = [s for s in otel_exporter.get_finished_spans() if s.name == "claude_native.usage"]
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs["gen_ai.usage.input_tokens"] == 1523
    assert attrs["gen_ai.usage.output_tokens"] == 847
    assert attrs["gen_ai.usage.total_tokens"] == 1523 + 847
    assert attrs["gen_ai.usage.cache_read_input_tokens"] == 200
    assert attrs["gen_ai.usage.cache_creation_input_tokens"] == 50


@pytest.mark.asyncio
async def test_post_session_usage_without_token_usage_records_no_tokens(
    otel_exporter: InMemorySpanExporter,
) -> None:
    """
    A post with no ``token_usage`` records no token attributes.

    Cost posts and context-window-only posts reach the same helper carrying
    a usage snapshot but no new counts. Falling back to that snapshot would
    re-record a figure already counted, or report a 0-token turn on every
    cost tick.
    """
    async with _ok_usage_client() as client:
        await forwarder._post_external_session_usage(
            client,
            session_id="conv_abc123",
            usage={"cumulative_cost_usd": 0.42, "model": "claude-opus-4-8"},
        )

    spans = [s for s in otel_exporter.get_finished_spans() if s.name == "claude_native.usage"]
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert not [key for key in attrs if key.startswith("gen_ai.usage.")]


@pytest.mark.asyncio
async def test_forwarder_records_each_api_call_usage_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    otel_exporter: InMemorySpanExporter,
) -> None:
    """
    Each assistant API call contributes exactly one usage span.

    The usage POST re-fires whenever the statusLine gauge or the context
    window moves, which happens several times per API call. Recording the
    snapshot on each of those would make a backend that SUMS
    ``gen_ai.usage.*`` across spans multiply-count the same prompt. Only a
    new completed assistant record may add a span.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"

    def _assistant(uuid: str, text: str, usage: dict[str, int]) -> str:
        """
        Build one assistant JSONL line carrying ``message.usage``.

        :param uuid: Transcript entry uuid, e.g. ``"a1"``.
        :param text: Assistant text content.
        :param usage: Anthropic ``message.usage`` block for the call.
        :returns: A JSON-encoded transcript line.
        """
        return json.dumps(
            {
                "type": "assistant",
                "uuid": uuid,
                "message": {
                    "role": "assistant",
                    "model": "claude-opus-4-8",
                    "content": [{"type": "text", "text": text}],
                    "usage": usage,
                },
            }
        )

    # The statusLine gauge moves every poll (a streaming message's output
    # grows, cache reads land) — the churn that used to re-record tokens.
    status_box = {"value": {"input_tokens": 1000, "output_tokens": 10}}
    monkeypatch.setattr(
        forwarder,
        "read_claude_context_state",
        lambda _bridge: {"context_window_size": 200_000, "current_usage": status_box["value"]},
    )

    transcript_path.write_text(
        _assistant("a1", "hi", {"input_tokens": 1000, "output_tokens": 50}) + "\n",
        encoding="utf-8",
    )
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=0,
        byte_offset=0,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, 0),
    )
    dedupe = forwarder._ForwardDedupeState()
    retry_tracker = forwarder._PostRetryTracker()

    transport = httpx.MockTransport(lambda _request: httpx.Response(202, json={}))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll against the shared cursor state."""
            nonlocal state
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=retry_tracker,
                dedupe=dedupe,
            )

        await poll()
        # Same API call, gauge still moving: re-posts usage, records nothing.
        status_box["value"] = {"input_tokens": 1000, "output_tokens": 40}
        await poll()
        status_box["value"] = {
            "input_tokens": 1000,
            "output_tokens": 50,
            "cache_read_input_tokens": 900,
        }
        await poll()

        recorded = _recorded_token_spans(otel_exporter)
        assert recorded == [(1000, 50)], "one completed API call must record exactly one span"

        # A second API call is new usage and does add a span.
        with transcript_path.open("a", encoding="utf-8") as fh:
            fh.write(_assistant("a2", "more", {"input_tokens": 2200, "output_tokens": 80}) + "\n")
        await poll()

    assert _recorded_token_spans(otel_exporter) == [(1000, 50), (2200, 80)]
    assert dedupe.recorded_token_usage == {"input_tokens": 2200, "output_tokens": 80}


def _status_gauge(context_tokens: int, *, output_tokens: int = 10) -> dict[str, object]:
    """
    Build a statusLine ``context.json`` payload whose context is ``context_tokens``.

    :param context_tokens: Input tokens the gauge reports, e.g. ``30_000``.
    :param output_tokens: Output tokens the gauge reports, e.g. ``10``.
    :returns: A parsed ``context.json`` payload.
    """
    return {
        "context_window_size": 200_000,
        "current_usage": {"input_tokens": context_tokens, "output_tokens": output_tokens},
    }


def _transcript_cursor(
    transcript_path: Path, *, line_cursor: int = 0, byte_offset: int = 0
) -> forwarder.TranscriptForwardState:
    """
    Build a forward state that has read ``transcript_path`` up to ``byte_offset``.

    :param transcript_path: Claude JSONL transcript.
    :param line_cursor: Lines already read.
    :param byte_offset: Bytes already read.
    :returns: Cursor state at that offset.
    """
    return forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=line_cursor,
        byte_offset=byte_offset,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, byte_offset),
    )


def _posted_context_tokens(requests: list[httpx.Request]) -> list[int]:
    """
    Collect ``context_tokens`` from every ``external_session_usage`` post.

    :param requests: Requests the mock transport received, in order.
    :returns: Each usage post's ``context_tokens``.
    """
    posted: list[int] = []
    for request in requests:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"]["context_tokens"])
    return posted


@pytest.mark.asyncio
async def test_quiet_poll_posts_a_context_gauge_written_after_the_last_item(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A gauge that moves after the poll that read the turn's last item still reaches the server.

    Claude can rewrite ``context.json`` after the transcript record that ends a turn. The
    next poll reads no items, and it must still post the new context, or the ring stays a
    model call behind until another item arrives.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    gauge = {"value": _status_gauge(30_000)}
    monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _bridge: gauge["value"])
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll against the shared cursor state."""
            nonlocal state
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
            )

        await poll()
        assert _posted_context_tokens(requests) == [30_000]

        gauge["value"] = _status_gauge(30_555)
        await poll()
        assert _posted_context_tokens(requests) == [30_000, 30_555]


@pytest.mark.asyncio
async def test_quiet_poll_with_an_unchanged_gauge_posts_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Quiet polls send no request while the gauge equals the last value posted.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: _status_gauge(30_000)
    )
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll against the shared cursor state."""
            nonlocal state
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
            )

        await poll()
        assert _posted_context_tokens(requests) == [30_000]
        posts_after_items = len(requests)
        for _ in range(5):
            await poll()

    assert len(requests) == posts_after_items


@pytest.mark.asyncio
async def test_quiet_poll_retries_a_failed_context_post(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A quiet poll whose context post fails posts it again on the next quiet poll.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    gauge = {"value": _status_gauge(30_000)}
    monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _bridge: gauge["value"])
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []
    fail_usage = {"value": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fail_usage["value"] and b"external_session_usage" in request.content:
            return httpx.Response(503, json={})
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll against the shared cursor state."""
            nonlocal state
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
            )

        await poll()
        gauge["value"] = _status_gauge(30_555)
        fail_usage["value"] = True
        await poll()
        assert dedupe.usage is not None and dedupe.usage["context_tokens"] == 30_000
        fail_usage["value"] = False
        await poll()

    assert _posted_context_tokens(requests) == [30_000, 30_555, 30_555]
    assert dedupe.usage is not None and dedupe.usage["context_tokens"] == 30_555


@pytest.mark.asyncio
async def test_quiet_poll_bounded_by_the_poll_snapshot_posts_a_moved_gauge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A quiet poll posts a moved gauge with the arguments the poll loop passes.

    The loop always bounds the read at the snapshot end its rewind check looked at, so a
    quiet poll that posts only for an unbounded read never posts in a real session.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    gauge = {"value": _status_gauge(30_000)}
    monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _bridge: gauge["value"])
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll bounded the way the poll loop bounds it."""
            nonlocal state
            _hooks_cutoff, snapshot_end = forwarder._poll_snapshot(
                bridge_dir / forwarder._HOOKS_FILE, transcript_path
            )
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
                end_offset=snapshot_end,
            )

        await poll()
        assert _posted_context_tokens(requests) == [30_000]

        gauge["value"] = _status_gauge(30_547)
        await poll()
        assert _posted_context_tokens(requests) == [30_000, 30_547]
        posts_after_move = len(requests)
        for _ in range(3):
            await poll()

    assert len(requests) == posts_after_move


@pytest.mark.asyncio
async def test_rewind_old_branch_quiet_read_posts_no_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A quiet read draining a rewind's old branch posts no context.

    The gauge then describes the branch the rewind moved to, not the session being drained.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: _status_gauge(30_000)
    )
    end_offset = transcript_path.stat().st_size
    state = _transcript_cursor(transcript_path, line_cursor=1, byte_offset=end_offset)
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=forwarder._ForwardDedupeState(),
            end_offset=end_offset,
            rewind_old_branch=True,
        )

    assert requests == []


def _posted_usages(requests: list[httpx.Request]) -> list[dict[str, Any]]:
    """
    Collect the ``data`` of every ``external_session_usage`` post.

    :param requests: Requests the mock transport received, in order.
    :returns: Each usage post's data, e.g. ``{"context_tokens": 30000, ...}``.
    """
    posted: list[dict[str, Any]] = []
    for request in requests:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"])
    return posted


@pytest.mark.asyncio
async def test_quiet_poll_posts_only_a_context_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A quiet poll posts when ``context_tokens`` moves, not when only output tokens do.

    Claude rewrites the gauge while a reply streams, and most rewrites only bump output
    tokens, which the server ignores. The post after new items skips them too.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    gauge = {"value": _status_gauge(30_000, output_tokens=10)}
    monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _bridge: gauge["value"])
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll bounded the way the poll loop bounds it."""
            nonlocal state
            _hooks_cutoff, snapshot_end = forwarder._poll_snapshot(
                bridge_dir / forwarder._HOOKS_FILE, transcript_path
            )
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
                end_offset=snapshot_end,
            )

        await poll()
        assert [u["output_tokens"] for u in _posted_usages(requests)] == [10]

        for output_tokens in (40, 90, 160):
            gauge["value"] = _status_gauge(30_000, output_tokens=output_tokens)
            await poll()
        assert len(_posted_usages(requests)) == 1

        gauge["value"] = _status_gauge(30_547, output_tokens=200)
        await poll()
        assert [(u["context_tokens"], u["output_tokens"]) for u in _posted_usages(requests)] == [
            (30_000, 10),
            (30_547, 200),
        ]

        gauge["value"] = _status_gauge(30_547, output_tokens=260)
        await poll()
        assert len(_posted_usages(requests)) == 2

        with transcript_path.open("a", encoding="utf-8") as transcript:
            entry = _assistant_entry(
                model="claude-opus-4-8",
                input_tokens=1200,
                output_tokens=60,
                request_id="req_second",
                message_id="msg_second",
            )
            transcript.write(json.dumps(entry) + "\n")
        await poll()

    assert [(u["context_tokens"], u["output_tokens"]) for u in _posted_usages(requests)] == [
        (30_000, 10),
        (30_547, 200),
    ]


@pytest.mark.asyncio
async def test_model_call_posts_its_context_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    otel_exporter: InMemorySpanExporter,
) -> None:
    """
    A quiet poll mid-call and the call's transcript record send one context post.

    The quiet poll posts the call's new context while output still streams. The poll that
    reads the record sees only output tokens moved, so it posts no usage, and the call
    still records its one token span.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    gauge = {"value": _status_gauge(30_000, output_tokens=50)}
    monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _bridge: gauge["value"])
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll bounded the way the poll loop bounds it."""
            nonlocal state
            _hooks_cutoff, snapshot_end = forwarder._poll_snapshot(
                bridge_dir / forwarder._HOOKS_FILE, transcript_path
            )
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
                end_offset=snapshot_end,
            )

        await poll()
        requests.clear()

        # The next model call: its context lands while the reply streams.
        gauge["value"] = _status_gauge(31_200, output_tokens=12)
        await poll()
        gauge["value"] = _status_gauge(31_200, output_tokens=75)
        with transcript_path.open("a", encoding="utf-8") as transcript:
            entry = _assistant_entry(
                model="claude-opus-4-8",
                input_tokens=31_200,
                output_tokens=75,
                request_id="req_second",
                message_id="msg_second",
            )
            transcript.write(json.dumps(entry) + "\n")
        await poll()

    assert [(u["context_tokens"], u["output_tokens"]) for u in _posted_usages(requests)] == [
        (31_200, 12),
    ]
    assert state.byte_offset == transcript_path.stat().st_size
    assert _recorded_token_spans(otel_exporter)[-1] == (31_200, 75)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_field",
    [{"model": "claude-opus-4-7"}, {"cumulative_output_tokens": 4}],
)
async def test_usage_post_follows_any_field_the_server_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_field: dict[str, object],
) -> None:
    """
    A quiet poll posts when a stored field other than ``context_tokens`` differs.

    :param stored_field: A field the server reads, set on the last posted usage so it
        alone differs from the gauge, e.g. ``{"model": "claude-opus-4-7"}``.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        transcript_path,
        [_assistant_entry(model="claude-opus-4-8", input_tokens=1000, output_tokens=50)],
    )
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: _status_gauge(30_000)
    )
    state = _transcript_cursor(transcript_path)
    dedupe = forwarder._ForwardDedupeState()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def poll() -> None:
            """Run one forwarder poll bounded the way the poll loop bounds it."""
            nonlocal state
            _hooks_cutoff, snapshot_end = forwarder._poll_snapshot(
                bridge_dir / forwarder._HOOKS_FILE, transcript_path
            )
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
                end_offset=snapshot_end,
            )

        await poll()
        await poll()
        assert len(_posted_usages(requests)) == 1
        assert dedupe.usage is not None
        dedupe.usage = {**dedupe.usage, **stored_field}
        await poll()

    assert [u["context_tokens"] for u in _posted_usages(requests)] == [30_000, 30_000]


def _recorded_token_spans(exporter: InMemorySpanExporter) -> list[tuple[int, int]]:
    """
    Collect ``(input_tokens, output_tokens)`` from every usage span recorded.

    :param exporter: In-memory exporter holding the finished spans.
    :returns: One pair per span that carried token attributes, in order.
    """
    pairs: list[tuple[int, int]] = []
    for span in exporter.get_finished_spans():
        attrs = dict(span.attributes or {})
        if "gen_ai.usage.input_tokens" in attrs:
            pairs.append((attrs["gen_ai.usage.input_tokens"], attrs["gen_ai.usage.output_tokens"]))
    return pairs


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # The cost tag and the derived context gauge are not token counters.
        (
            {"context_tokens": 1773, "input_tokens": 1523, "output_tokens": 847},
            {"input_tokens": 1523, "output_tokens": 847},
        ),
        ({"cumulative_cost_usd": 0.42, "model": "claude-opus-4-8"}, None),
        ({"context_tokens": 1773}, None),
        (None, None),
    ],
)
def test_gen_ai_usage_tokens_keeps_only_token_counters(
    usage: dict[str, float | str] | None,
    expected: dict[str, int] | None,
) -> None:
    """
    Only real input/output token counters survive into the OTel payload.

    :param usage: Usage payload posted to the Sessions API.
    :param expected: Token counts to record, or ``None`` for no recording.
    """
    assert forwarder._gen_ai_usage_tokens(usage) == expected


# ── session cost reconciliation (max(S, C)) ───────────────────────────


@pytest.mark.parametrize(
    "state,expected",
    [
        ({"total_cost_usd": 0.5}, 0.5),
        ({"total_cost_usd": 0}, 0.0),
        ({"total_cost_usd": -1.0}, None),  # negative rejected
        ({"total_cost_usd": True}, None),  # bool rejected (not a real cost)
        ({"total_cost_usd": "x"}, None),  # non-numeric rejected
        ({}, None),  # absent
        (None, None),  # no statusLine yet
    ],
)
def test_cumulative_cost_from_status_state(
    state: dict[str, Any] | None, expected: float | None
) -> None:
    """Only a non-negative numeric ``total_cost_usd`` yields a cost."""
    assert forwarder._cumulative_cost_from_status_state(state) == expected


def test_transcript_cost_size_cached_recomputes_only_on_growth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    The cost is recomputed only when the transcript's byte size changes.

    Guards the per-poll optimization: an unchanged transcript must not be
    re-parsed every 0.25s tick, but a grown one must be re-priced.
    """
    calls: list[Path] = []

    def fake_tally(
        path: Path, *, include_sidechains: bool, tally: bridge.TranscriptCostTally | None = None
    ) -> bridge.TranscriptCostTally:
        calls.append(path)
        return bridge.TranscriptCostTally(
            include_sidechains=include_sidechains,
            cost_by_response={("record", 1): float(path.stat().st_size)},
        )

    monkeypatch.setattr(forwarder, "tally_transcript_cost", fake_tally)
    cache: dict[Path, forwarder._TranscriptCostCacheEntry] = {}
    path = tmp_path / "t.jsonl"
    path.write_text("abc", encoding="utf-8")  # 3 bytes
    assert forwarder._transcript_cost_size_cached(
        path, include_sidechains=True, cache=cache
    ) == pytest.approx(3.0)
    # Second call at the same size → served from cache, no recompute.
    assert forwarder._transcript_cost_size_cached(
        path, include_sidechains=True, cache=cache
    ) == pytest.approx(3.0)
    assert len(calls) == 1
    # File grows → recompute.
    path.write_text("abcdef", encoding="utf-8")  # 6 bytes
    assert forwarder._transcript_cost_size_cached(
        path, include_sidechains=True, cache=cache
    ) == pytest.approx(6.0)
    assert len(calls) == 2
    # Missing file → None, no recompute attempt recorded as a priced call.
    assert (
        forwarder._transcript_cost_size_cached(
            tmp_path / "missing.jsonl", include_sidechains=True, cache=cache
        )
        is None
    )


def test_transcript_cost_reprices_only_appended_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A grown transcript is priced from its appended records, not re-read from byte 0,
    and a later record for an already-priced response still replaces that response's cost."""
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=10.0, output_per_token=20.0)
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda model: pricing)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    monkeypatch.setattr(bridge, "_TRANSCRIPT_PRICING_CACHE", {})
    path = tmp_path / "session.jsonl"
    _write_transcript_jsonl(
        path,
        [
            _assistant_entry(model="m", input_tokens=1, output_tokens=1, message_id=f"msg_{index}")
            for index in range(2000)
        ],
    )
    cache: dict[Path, forwarder._TranscriptCostCacheEntry] = {}
    assert forwarder._transcript_cost_size_cached(
        path, include_sidechains=False, cache=cache
    ) == pytest.approx(60_000.0)

    priced_size = path.stat().st_size
    appended = "".join(
        json.dumps(entry) + "\n"
        for entry in (
            _assistant_entry(model="m", input_tokens=2, output_tokens=3, message_id="msg_1999"),
            _assistant_entry(model="m", input_tokens=1, output_tokens=1, message_id="msg_new"),
        )
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(appended)
    bytes_read = count_bytes_read(monkeypatch, tmp_path)
    cost = forwarder._transcript_cost_size_cached(path, include_sidechains=False, cache=cache)

    assert cost == pytest.approx(60_080.0)
    reread = bytes_read.get("session.jsonl", 0)
    assert reread < priced_size // 4, (
        f"re-read {reread} bytes of a {priced_size}-byte transcript it had already priced "
        f"to price {len(appended)} appended bytes"
    )


@pytest.mark.parametrize("rewrite", ["shrunk", "rewritten_larger", "rewritten_as_read_ends"])
def test_transcript_cost_reprices_a_rewritten_transcript_from_its_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rewrite: str
) -> None:
    """A transcript rewritten in place, as compaction does, is priced from its new contents
    rather than from the tally of the records it replaced, even when the rewrite lands
    while the poll that priced the old records still has the file open."""
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=10.0, output_per_token=20.0)
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda model: pricing)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    monkeypatch.setattr(bridge, "_TRANSCRIPT_PRICING_CACHE", {})
    path = tmp_path / "session.jsonl"

    def write_records(prefix: str, count: int, tokens: int) -> None:
        _write_transcript_jsonl(
            path,
            [
                _assistant_entry(
                    model="m",
                    input_tokens=tokens,
                    output_tokens=tokens,
                    message_id=f"{prefix}_{index}",
                )
                for index in range(count)
            ],
        )

    write_records("old", 3, 1)
    priced_size = path.stat().st_size
    new_count = 1 if rewrite == "shrunk" else 4
    if rewrite == "rewritten_as_read_ends":
        file_access.run_at_end_of_file(
            monkeypatch, path, lambda: write_records("new", new_count, 2)
        )
    cache: dict[Path, forwarder._TranscriptCostCacheEntry] = {}
    assert forwarder._transcript_cost_size_cached(
        path, include_sidechains=False, cache=cache
    ) == pytest.approx(90.0)

    if rewrite != "rewritten_as_read_ends":
        write_records("new", new_count, 2)
    assert (path.stat().st_size > priced_size) == (rewrite != "shrunk")
    assert forwarder._transcript_cost_size_cached(
        path, include_sidechains=False, cache=cache
    ) == pytest.approx(60.0 * new_count)


def test_session_cost_estimate_takes_max_of_status_and_transcript_sum(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    ``C`` sums parent + sub-agent transcript cost; the result is max(S, C).

    During a sub-agent run the real-time transcript sum (C) exceeds the
    lagging statusLine total (S), so C is used — this is what lets the
    parent budget see the sub-agent's spend mid-turn. Once S settles
    higher than C, S is used.
    """
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")
    subagents_dir = forwarder._subagents_dir_for_transcript(parent)
    subagents_dir.mkdir(parents=True)
    sub_path = subagents_dir / "agent-aaa.jsonl"
    sub_path.write_text("sub", encoding="utf-8")

    per_path_cost = {parent: 0.10, sub_path: 0.55}

    def fake_tally(
        path: Path, *, include_sidechains: bool, tally: bridge.TranscriptCostTally | None = None
    ) -> bridge.TranscriptCostTally:
        cost = per_path_cost.get(path)
        return bridge.TranscriptCostTally(
            include_sidechains=include_sidechains,
            cost_by_response={} if cost is None else {("record", 1): cost},
        )

    monkeypatch.setattr(forwarder, "tally_transcript_cost", fake_tally)
    entries = [
        forwarder.SubagentEntry(subagent_id="aaa", child_conversation_id="conv_child"),
        # No transcript on disk yet: unpriceable, so it has no estimate.
        forwarder.SubagentEntry(subagent_id="bbb", child_conversation_id="conv_pending"),
    ]
    subagent_costs = forwarder._subagent_cost_estimates(parent, entries, {})
    # Estimates are keyed by the child conversation, not the Claude agent id.
    assert subagent_costs == {"conv_child": pytest.approx(0.55)}

    # S stale ($0.005) < C (0.10 + 0.55 = 0.65) → C wins (mid-run).
    assert forwarder._session_cost_estimate(
        parent_transcript_path=parent,
        subagent_costs=subagent_costs,
        status_cost=0.005,
        cost_cache={},
    ) == pytest.approx(0.65)

    # S settled ($2.00) > C → S wins (no double-count after settle).
    assert forwarder._session_cost_estimate(
        parent_transcript_path=parent,
        subagent_costs=subagent_costs,
        status_cost=2.0,
        cost_cache={},
    ) == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_forward_session_cost_splits_display_and_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    ``_forward_session_cost`` posts S for display and max(S, C) for policy.

    With a sub-agent present the two fields advance independently and
    monotonically:

    - ``cumulative_cost_usd`` (display) = the statusLine total S verbatim,
      so the badge matches ``/cost``. It stays frozen while S is frozen,
      then jumps when the turn settles.
    - ``policy_cost_usd`` (enforcement) = max(S, transcript estimate C),
      so the gate sees in-flight sub-agent spend while S is frozen.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")

    # statusLine total (S) and transcript estimate (C) are both stubbed so
    # the test can drive them independently across polls.
    status_box = {"value": 0.01}
    monkeypatch.setattr(
        forwarder,
        "read_claude_context_state",
        lambda _bridge: {"total_cost_usd": status_box["value"]},
    )
    estimate_box = {"value": 0.65}
    monkeypatch.setattr(
        forwarder,
        "_session_cost_estimate",
        lambda **_kwargs: estimate_box["value"],
    )
    subagent_state = forwarder.SubagentForwardState(
        subagents={
            "aaa": forwarder.SubagentEntry(subagent_id="aaa", child_conversation_id="conv_child")
        }
    )
    dedupe = forwarder._ForwardDedupeState()

    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"])
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:

        async def run() -> None:
            await forwarder._forward_session_cost(
                client=client,
                session_id="conv_parent",
                bridge_dir=bridge_dir,
                parent_transcript_path=parent,
                subagent_state=subagent_state,
                dedupe=dedupe,
                cost_cache={},
            )

        # First poll: display = S (0.01) verbatim, policy = max(0.01, 0.65).
        # If display showed 0.65 here, the badge would diverge from /cost —
        # the exact bug this split fixes.
        await run()
        assert posted == [
            {
                "cumulative_cost_usd": pytest.approx(0.01),
                "policy_cost_usd": pytest.approx(0.65),
            }
        ]
        assert dedupe.posted_cost == pytest.approx(0.01)
        assert dedupe.posted_policy_cost == pytest.approx(0.65)

        # Nothing changed → neither field re-posts. A 2nd post would mean a
        # dedupe baseline wasn't honored.
        await run()
        assert len(posted) == 1

        # A lower transcript read must NOT walk policy back, and S is
        # unchanged → no post at all (both fields monotonic).
        estimate_box["value"] = 0.40
        await run()
        assert len(posted) == 1

        # C advances while S stays frozen (sub-agent still running): only
        # policy_cost_usd re-posts. Proves the badge (S) stays put mid-turn
        # while the gate sees the rising in-flight cost.
        estimate_box["value"] = 0.90
        await run()
        assert posted[-1] == {"policy_cost_usd": pytest.approx(0.90)}
        assert dedupe.posted_policy_cost == pytest.approx(0.90)
        # Display baseline untouched — S never advanced.
        assert dedupe.posted_cost == pytest.approx(0.01)

        # Turn settles: S jumps to the sub-agent-inclusive total. Display
        # advances; policy advances to the same settled value. Both post.
        status_box["value"] = 0.95
        estimate_box["value"] = 0.95
        await run()
        assert posted[-1] == {
            "cumulative_cost_usd": pytest.approx(0.95),
            "policy_cost_usd": pytest.approx(0.95),
        }
        assert dedupe.posted_cost == pytest.approx(0.95)
        assert dedupe.posted_policy_cost == pytest.approx(0.95)


@pytest.mark.asyncio
async def test_forward_session_cost_prices_saved_inference_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Saved bindings price child spend; invalid bindings still forward known cost."""
    from omnigent.llms.context_window import ModelPricing

    def provider(rate: float, *, default: bool) -> dict[str, Any]:
        return {
            "kind": "local",
            "default": default,
            "anthropic": {
                "base_url": "${OMNI_NATIVE_PRICING_ENDPOINT}",
                "api_key": "${OMNI_NATIVE_PRICING_KEY}",
                "pricing": {"input_per_million": rate, "output_per_million": 0.0},
            },
        }

    monkeypatch.delenv("OMNI_NATIVE_PRICING_ENDPOINT", raising=False)
    monkeypatch.delenv("OMNI_NATIVE_PRICING_KEY", raising=False)
    ambient_config: dict[str, Any] = {"providers": {"ambient": provider(1.0, default=True)}}
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config._load_config",
        lambda: ambient_config,
    )
    saved_path = tmp_path / "inference.json"
    saved_path.write_text(
        json.dumps(
            {
                "providers": {
                    "cheap-default": provider(0.25, default=True),
                    "launch-named": provider(7.0, default=False),
                },
                "inference": {"harnesses": {"claude-native": {"provider": "launch-named"}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OMNIGENT_INFERENCE_CONFIG", str(saved_path))
    monkeypatch.setattr(bridge, "_TRANSCRIPT_PRICING_CACHE", {})
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda _model: pytest.fail("Static provider rates must not query the catalog"),
    )
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    child = forwarder._subagents_dir_for_transcript(parent) / "agent-aaa.jsonl"
    child.parent.mkdir(parents=True)
    for path, tokens in [(parent, 100_000), (child, 200_000)]:
        path.write_text(
            json.dumps(
                {
                    "message": {
                        "role": "assistant",
                        "model": "self-hosted",
                        "usage": {"input_tokens": tokens, "output_tokens": 0},
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _: {"total_cost_usd": 0.01})
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"])
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:

        async def poll() -> None:
            await forwarder._forward_session_cost(
                client=client,
                session_id="conv_parent",
                bridge_dir=bridge_dir,
                parent_transcript_path=parent,
                subagent_state=forwarder.SubagentForwardState(
                    subagents={
                        "aaa": forwarder.SubagentEntry(
                            subagent_id="aaa", child_conversation_id="conv_child"
                        )
                    }
                ),
                dedupe=forwarder._ForwardDedupeState(),
                cost_cache={},
            )

        await poll()
        caplog.clear()
        monkeypatch.delenv("OMNIGENT_INFERENCE_CONFIG")
        ambient_config.clear()
        ambient_config["inference"] = {
            "harnesses": {"claude-native": {"provider": "removed-provider"}}
        }
        monkeypatch.setattr(
            "omnigent.llms.context_window.fetch_model_pricing",
            lambda _: ModelPricing(input_per_token=3.0 / 1_000_000, output_per_token=0.0),
        )
        await poll()
        assert "Could not resolve transcript pricing provider; using legacy pricing" in caplog.text
    assert posted == [
        {
            "cumulative_cost_usd": pytest.approx(0.01),
            "policy_cost_usd": pytest.approx(2.1),
            "subagent_costs_usd": {"conv_child": pytest.approx(1.4)},
        },
        {
            "cumulative_cost_usd": pytest.approx(0.01),
            "policy_cost_usd": pytest.approx(0.9),
            "subagent_costs_usd": {"conv_child": pytest.approx(0.6)},
        },
    ]


@pytest.mark.asyncio
async def test_forward_session_cost_attaches_changed_subagent_estimates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Per-child estimates ride a cost post when they changed, and never post alone."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")
    status_box = {"value": 0.01}
    monkeypatch.setattr(
        forwarder,
        "read_claude_context_state",
        lambda _bridge: {"total_cost_usd": status_box["value"]},
    )
    monkeypatch.setattr(forwarder, "_session_cost_estimate", lambda **_kw: status_box["value"])
    estimates = {"value": {"conv_child": 0.2}}
    monkeypatch.setattr(
        forwarder, "_subagent_cost_estimates", lambda *_args: dict(estimates["value"])
    )
    subagent_state = forwarder.SubagentForwardState(
        subagents={
            "aaa": forwarder.SubagentEntry(subagent_id="aaa", child_conversation_id="conv_child")
        }
    )
    dedupe = forwarder._ForwardDedupeState()
    posted: list[dict[str, Any]] = []
    fail_next = {"value": False}

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content)["data"])
        if fail_next["value"]:
            fail_next["value"] = False
            return httpx.Response(500, request=request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:

        async def run() -> None:
            await forwarder._forward_session_cost(
                client=client,
                session_id="conv_parent",
                bridge_dir=bridge_dir,
                parent_transcript_path=parent,
                subagent_state=subagent_state,
                dedupe=dedupe,
                cost_cache={},
            )

        await run()
        assert posted[-1]["subagent_costs_usd"] == {"conv_child": pytest.approx(0.2)}
        # An estimate that moves while neither cost advances waits: an
        # estimate-only post would be rejected by servers without the key.
        estimates["value"] = {"conv_child": 0.3}
        await run()
        assert len(posted) == 1
        status_box["value"] = 0.5
        await run()
        assert posted[-1]["subagent_costs_usd"] == {"conv_child": pytest.approx(0.3)}
        # Unchanged estimates are not re-sent with the next cost advance.
        status_box["value"] = 0.6
        await run()
        assert "subagent_costs_usd" not in posted[-1]
        assert len(posted) == 3
        # A failed post is not delivery: the retry carries the estimate again.
        estimates["value"] = {"conv_child": 0.4}
        status_box["value"] = 0.7
        fail_next["value"] = True
        await run()
        dedupe.cost_retry_not_before = 0.0  # skip the backoff wait
        await run()
        assert [post.get("subagent_costs_usd") for post in posted[-2:]] == [
            {"conv_child": pytest.approx(0.4)}
        ] * 2


@pytest.mark.asyncio
async def test_forward_session_cost_posts_status_when_no_subagents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    With no sub-agents, display and policy are both the statusLine total.

    There is no statusLine lag to correct without a sub-agent, so the
    transcript estimator must not run and both ``cumulative_cost_usd``
    (display) and ``policy_cost_usd`` (enforcement) equal S — they only
    diverge while a sub-agent is mid-run.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: {"total_cost_usd": 0.25}
    )

    def _fail_estimate(**_kwargs: Any) -> float | None:
        raise AssertionError("estimator must not run without sub-agents")

    monkeypatch.setattr(forwarder, "_session_cost_estimate", _fail_estimate)
    dedupe = forwarder._ForwardDedupeState()
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"])
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._forward_session_cost(
            client=client,
            session_id="conv_parent",
            bridge_dir=bridge_dir,
            parent_transcript_path=parent,
            subagent_state=forwarder.SubagentForwardState(subagents={}),
            dedupe=dedupe,
            cost_cache={},
        )
    # Both fields = S (0.25). policy_cost_usd present so the gate has a value
    # without a sub-agent too; if it were missing, the engine would fall back
    # to total_cost_usd (also S) — but the forwarder posts it explicitly.
    assert posted == [
        {
            "cumulative_cost_usd": pytest.approx(0.25),
            "policy_cost_usd": pytest.approx(0.25),
        }
    ]
    assert dedupe.posted_cost == pytest.approx(0.25)
    assert dedupe.posted_policy_cost == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_forward_session_cost_backs_off_after_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: {"total_cost_usd": 0.25}
    )
    now = {"value": 100.0}
    monkeypatch.setattr(forwarder.time, "monotonic", lambda: now["value"])
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"retry-after": "5"}, request=request)
        return httpx.Response(200, json={}, request=request)

    dedupe = forwarder._ForwardDedupeState()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        kwargs = {
            "client": client,
            "session_id": "conv_parent",
            "bridge_dir": bridge_dir,
            "parent_transcript_path": parent,
            "subagent_state": forwarder.SubagentForwardState(subagents={}),
            "dedupe": dedupe,
            "cost_cache": {},
        }
        await forwarder._forward_session_cost(**kwargs)
        assert len(requests) == 1
        assert dedupe.cost_retry_failures == 1
        assert dedupe.cost_retry_not_before == pytest.approx(105.0)

        before_retry = requests.copy()
        await forwarder._forward_session_cost(**kwargs)
        assert requests == before_retry

        now["value"] = 105.0
        await forwarder._forward_session_cost(**kwargs)

    assert len(requests) == 2
    assert dedupe.cost_retry_failures == 0
    assert dedupe.cost_retry_not_before == 0.0
    assert dedupe.posted_cost == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_forward_session_cost_tags_display_advance_with_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A display-cost (S) advance is tagged with the statusLine's active model.

    claude-native sends no token counts with its cost, so the server has
    nothing to attribute the cost to in the per-model TOKEN USAGE view without
    a ``model`` tag — it would drop the cost from that view. The forwarder
    rides the statusLine model (captured in context.json) on the payload
    whenever the display cost advances. A policy-only mid-turn re-post (S
    frozen, only the gate estimate C advancing) carries NO model: there is no
    new display cost to attribute, so tagging it would be meaningless churn.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")

    status_box = {"value": 0.01}
    monkeypatch.setattr(
        forwarder,
        "read_claude_context_state",
        lambda _bridge: {"total_cost_usd": status_box["value"], "model": "claude-opus-4-8"},
    )
    estimate_box = {"value": 0.65}
    monkeypatch.setattr(
        forwarder,
        "_session_cost_estimate",
        lambda **_kwargs: estimate_box["value"],
    )
    subagent_state = forwarder.SubagentForwardState(
        subagents={
            "aaa": forwarder.SubagentEntry(subagent_id="aaa", child_conversation_id="conv_child")
        }
    )
    dedupe = forwarder._ForwardDedupeState()
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"])
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:

        async def run() -> None:
            await forwarder._forward_session_cost(
                client=client,
                session_id="conv_parent",
                bridge_dir=bridge_dir,
                parent_transcript_path=parent,
                subagent_state=subagent_state,
                dedupe=dedupe,
                cost_cache={},
            )

        # Display cost advances → the model rides along for per-model attribution.
        await run()
        assert posted == [
            {
                "cumulative_cost_usd": pytest.approx(0.01),
                "policy_cost_usd": pytest.approx(0.65),
                "model": "claude-opus-4-8",
            }
        ]

        # Mid-turn: S frozen, only C (policy) advances → policy-only re-post
        # carries NO model (no new display cost to attribute).
        estimate_box["value"] = 0.90
        await run()
        assert posted[-1] == {"policy_cost_usd": pytest.approx(0.90)}


def _seed_resume_cost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, cost_usd: float) -> Path:
    """Record a cold resume that seeded *cost_usd* into Claude session ``sid-resumed``."""
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    bridge_dir = bridge.bridge_dir_for_bridge_id("bridge_resumed")
    bridge.record_resume_cost_baseline(
        bridge_dir, claude_session_id="sid-resumed", cost_usd=cost_usd
    )
    return bridge_dir


async def _forward_status_cost(
    bridge_dir: Path,
    transcript: Path,
    dedupe: forwarder._ForwardDedupeState,
    cost: float,
    *,
    api_duration_ms: float,
) -> list[dict[str, Any]]:
    """Forward one statusLine total; return the ``external_session_usage`` data posted."""
    (bridge_dir / "context.json").write_text(
        json.dumps(
            {
                "context_window_size": 200_000,
                "total_cost_usd": cost,
                "total_api_duration_ms": api_duration_ms,
            }
        ),
        encoding="utf-8",
    )
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "external_session_usage":
            posted.append(body["data"])
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._forward_session_cost(
            client=client,
            session_id="conv_resumed",
            bridge_dir=bridge_dir,
            parent_transcript_path=transcript,
            subagent_state=forwarder.SubagentForwardState(subagents={}),
            dedupe=dedupe,
            cost_cache={},
        )
    return posted


@pytest.mark.parametrize(
    ("seed", "snapshots", "expected"),
    [
        # Claude reported $0 before its first API call, so it counted from zero
        # whatever that call then cost: a sub-cent seed, or a call above the seed.
        (1.25, [(0.0, 0), (0.05, 900)], [1.25, 1.30]),
        (0.005, [(0.0, 0), (0.003, 900)], [0.005, 0.008]),
        (0.05, [(0.0, 0), (0.10, 900)], [0.05, 0.15]),
        # The total from before the first call was missed, but any total below the
        # seed still proves a fresh count, however close to the seed it is.
        (1.25, [(0.05, 900)], [1.30]),
        (0.005, [(0.003, 900)], [0.008]),
        (100.0, [(99.995, 900)], [199.995]),
    ],
    ids=[
        "dollar-seed",
        "sub-cent-seed",
        "first-call-over-seed",
        "missed-startup-total",
        "missed-startup-sub-cent-seed",
        "missed-startup-just-below-seed",
    ],
)
@pytest.mark.asyncio
async def test_forward_session_cost_adds_a_seeded_cost_claude_did_not_restore(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    seed: float,
    snapshots: list[tuple[float, float]],
    expected: list[float],
) -> None:
    """
    A resumed Claude that counted from $0 still reports the session's whole cost.

    The server keeps only the highest total, so posting the new process's own
    count would hold the session at the seed until that count passed it.
    """
    bridge_dir = _seed_resume_cost(monkeypatch, tmp_path, cost_usd=seed)
    transcript = tmp_path / "sid-resumed.jsonl"
    dedupe = forwarder._ForwardDedupeState()
    posted: list[dict[str, Any]] = []
    for cost, api_duration_ms in snapshots:
        posted += await _forward_status_cost(
            bridge_dir, transcript, dedupe, cost, api_duration_ms=api_duration_ms
        )
    # A forwarder restarted under the same Claude process keeps the decision.
    restarted = forwarder._ForwardDedupeState()
    posted += await _forward_status_cost(
        bridge_dir, transcript, restarted, 0.5, api_duration_ms=5_000
    )

    totals = [*expected, seed + 0.5]
    assert [entry["cumulative_cost_usd"] for entry in posted] == pytest.approx(totals)
    assert [entry["policy_cost_usd"] for entry in posted] == pytest.approx(totals)
    assert bridge.read_resume_cost_baseline(bridge_dir) == bridge.ResumeCostBaseline(
        claude_session_id="sid-resumed", cost_usd=seed, restored=False
    )


@pytest.mark.parametrize(
    ("seed", "transcript_stem", "snapshots", "restored"),
    [
        # Claude restored the seed, so its total is already the session's.
        (1.25, "sid-resumed", [(1.25, 0), (1.30, 900)], True),
        (0.005, "sid-resumed", [(0.005, 0), (0.008, 900)], True),
        # The total from before the first call was missed; one above the seed is
        # taken as restored, so the seed is never counted twice.
        (0.05, "sid-resumed", [(0.10, 900)], True),
        # A Claude session started after the resume, e.g. by /clear, never got it.
        (1.25, "sid-cleared", [(0.05, 900)], None),
    ],
    ids=["restored", "restored-sub-cent-seed", "missed-startup-total", "other-claude-session"],
)
@pytest.mark.asyncio
async def test_forward_session_cost_keeps_a_cost_that_needs_no_seed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    seed: float,
    transcript_stem: str,
    snapshots: list[tuple[float, float]],
    restored: bool | None,
) -> None:
    """A restored total, or another Claude session's, is posted as reported."""
    bridge_dir = _seed_resume_cost(monkeypatch, tmp_path, cost_usd=seed)
    transcript = tmp_path / f"{transcript_stem}.jsonl"
    dedupe = forwarder._ForwardDedupeState()
    posted: list[dict[str, Any]] = []
    for cost, api_duration_ms in snapshots:
        posted += await _forward_status_cost(
            bridge_dir, transcript, dedupe, cost, api_duration_ms=api_duration_ms
        )

    assert [entry["cumulative_cost_usd"] for entry in posted] == pytest.approx(
        [cost for cost, _ in snapshots]
    )
    baseline = bridge.read_resume_cost_baseline(bridge_dir)
    assert baseline is not None and baseline.restored is restored


def _server_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        "error",
        request=httpx.Request("POST", "http://ap/v1/sessions/conv_parent/events"),
        response=httpx.Response(status, json={"detail": "error"}),
    )


async def test_a_failed_cost_post_ends_a_healthy_stretch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A pending cost retry that fails during a stuck event's backoff shows the server is in
    trouble, so the stretch around it doesn't count toward that event's retry budget."""
    clock = _ForwarderClock()
    monkeypatch.setattr(forwarder, "time", clock)
    forwarder._reset_forward_health()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: {"total_cost_usd": 0.01}
    )
    monkeypatch.setattr(forwarder, "_session_cost_estimate", lambda **_kwargs: 0.01)
    cost_posts: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cost_posts.append(json.loads(request.content))
        return httpx.Response(503, json={"detail": "Service Unavailable"})

    tracker = forwarder._PostRetryTracker(transient_budget_s=10.0)
    stuck = _server_error(500)
    assert tracker.record_failure("item:stuck", stuck, session_id="conv_parent").exhausted is False
    for _ in range(9):  # other posts get through: 8 s of the 10 s budget
        clock.now += 1.0
        tracker.clear("other")
    clock.now += 1.0
    assert tracker.record_failure("item:stuck", stuck, session_id="conv_parent").exhausted is False
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        clock.now += 1.0
        tracker.clear("other")
        clock.now += 2.0
        await forwarder._forward_session_cost(
            client=client,
            session_id="conv_parent",
            bridge_dir=bridge_dir,
            parent_transcript_path=parent,
            subagent_state=forwarder.SubagentForwardState(subagents={}),
            dedupe=forwarder._ForwardDedupeState(),
            cost_cache={},
        )
        clock.now += 2.0
        tracker.clear("other")
    clock.now += 1.0
    decision = tracker.record_failure("item:stuck", stuck, session_id="conv_parent")
    forwarder._reset_forward_health()

    assert cost_posts, "the cost post wasn't attempted, so the test didn't run"
    assert decision.exhausted is False


async def test_a_sub_agent_model_report_that_keeps_failing_is_retried_until_it_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sub-agent's model report that keeps failing while other posts get through isn't
    marked posted: it's retried, and lands once the server recovers."""
    clock = _ForwarderClock()
    monkeypatch.setattr(forwarder, "time", clock)
    forwarder._reset_forward_health()
    healthy = False
    reports: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reports.append(json.loads(request.content))
        if healthy:
            return httpx.Response(200, json={})
        return httpx.Response(503, json={"detail": "Service Unavailable"})

    tracker = forwarder._PostRetryTracker(
        base_delay_s=0.0, max_delay_s=0.0, transient_budget_s=0.5
    )
    entry = forwarder.SubagentEntry(
        subagent_id="aaa", child_conversation_id="conv_child", observed_model="claude-haiku-4-5"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(3):
            entry = await forwarder._post_subagent_model_if_new(
                client, entry=entry, parent_session_id="conv_parent", retry_tracker=tracker
            )
            # Other posts get through for the next second, so the budget runs.
            tracker.clear("other")
            clock.now += 1.0
            tracker.clear("other")
            clock.now += 1.0
        assert entry.posted_model is None, "the model was marked posted without being delivered"
        healthy = True
        entry = await forwarder._post_subagent_model_if_new(
            client, entry=entry, parent_session_id="conv_parent", retry_tracker=tracker
        )
    forwarder._reset_forward_health()

    assert len(reports) == 4
    assert entry.posted_model == "claude-haiku-4-5"


class _UsagePollHarness:
    """
    Drive forwarder polls the way the loop does: transcript items (with the context
    usage post), then the cost post.

    Records each ``external_session_usage`` body and answers it with ``ack``, or
    with ``fail_usage_status`` while that is set.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bridge_dir = tmp_path / "bridge"
        self.bridge_dir.mkdir()
        self.transcript = tmp_path / "sess.jsonl"
        self.transcript.write_text("", encoding="utf-8")
        self.status: dict[str, Any] = {
            "context_window_size": 200_000,
            "current_usage": {"input_tokens": 100, "output_tokens": 10},
            "total_cost_usd": 0.01,
            "model": "claude-opus-4-8",
        }
        monkeypatch.setattr(forwarder, "read_claude_context_state", lambda _bridge: self.status)
        self.ack: dict[str, Any] = {"queued": False}
        self.fail_usage_status: int | None = None
        self.usage_posts: list[dict[str, Any]] = []
        self.dedupe = forwarder._ForwardDedupeState()
        self.subagent_state = forwarder.SubagentForwardState(subagents={})
        self.cost_cache: dict[Path, Any] = {}
        self.state = forwarder.TranscriptForwardState(
            transcript_path=self.transcript,
            line_cursor=0,
            byte_offset=0,
            cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(self.transcript, 0),
        )
        self.retry_tracker = forwarder._PostRetryTracker()
        self._calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Record a usage body and answer it; accept every other post."""
        body = json.loads(request.content)
        if isinstance(body, dict) and body.get("type") == "external_session_usage":
            self.usage_posts.append(body["data"])
            if self.fail_usage_status is not None:
                return httpx.Response(self.fail_usage_status, request=request)
            return httpx.Response(200, json=self.ack)
        return httpx.Response(202, json={})

    def append_assistant(self, input_tokens: int, output_tokens: int) -> None:
        """Append one completed assistant call to the transcript."""
        self._calls += 1
        entry = _assistant_entry(
            model="claude-opus-4-8",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            message_id=f"msg_{self._calls}",
        )
        with self.transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    async def poll(self, client: httpx.AsyncClient) -> None:
        """One loop pass: the items step with the cost reader, then the cost post."""
        self.state = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=self.bridge_dir,
            agent_name="claude-native-ui",
            state=self.state,
            retry_tracker=self.retry_tracker,
            dedupe=self.dedupe,
            session_cost=functools.partial(
                forwarder._session_cost_post,
                session_id="conv_abc",
                bridge_dir=self.bridge_dir,
                parent_transcript_path=self.transcript,
                subagent_state=self.subagent_state,
                dedupe=self.dedupe,
                cost_cache=self.cost_cache,
            ),
        )
        await forwarder._forward_session_cost(
            client=client,
            session_id="conv_abc",
            bridge_dir=self.bridge_dir,
            parent_transcript_path=self.transcript,
            subagent_state=self.subagent_state,
            dedupe=self.dedupe,
            cost_cache=self.cost_cache,
        )

    def advance(self, *, cost: float, input_tokens: int) -> None:
        """New assistant output with its statusLine context and cost."""
        self.append_assistant(input_tokens, 10)
        self.status = {
            **self.status,
            "current_usage": {"input_tokens": input_tokens, "output_tokens": 10},
            "total_cost_usd": cost,
        }


@contextlib.asynccontextmanager
async def _usage_client(harness: _UsagePollHarness) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client answered by *harness*."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(harness.handler), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_usage_posts_stay_separate_without_the_server_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older server, or one with the feature off, gets today's two posts per poll."""
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        harness.advance(cost=0.02, input_tokens=200)
        await harness.poll(client)

    assert [sorted(post) for post in harness.usage_posts] == [
        ["context_tokens", "context_window", "input_tokens", "output_tokens"],
        ["cumulative_cost_usd", "model", "policy_cost_usd"],
    ] * 2
    assert harness.dedupe.merged_usage_accepted is False


@pytest.mark.asyncio
async def test_marked_ack_merges_a_polls_context_and_cost_into_one_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    After an acknowledgement carries the mark, a poll with both parts ready sends
    one post, with the cost in the poll's first usage request (never later than the
    separate cost post would be), and both baselines advance.
    """
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        # The first poll learns the mark, so it still sends two posts.
        assert len(harness.usage_posts) == 2
        harness.advance(cost=0.02, input_tokens=200)
        await harness.poll(client)

    assert harness.usage_posts[2:] == [
        {
            "input_tokens": 200,
            "output_tokens": 10,
            "context_tokens": 200,
            "context_window": 200_000,
            "cumulative_cost_usd": pytest.approx(0.02),
            "policy_cost_usd": pytest.approx(0.02),
            "model": "claude-opus-4-8",
        }
    ]
    assert harness.dedupe.posted_cost == pytest.approx(0.02)
    assert harness.dedupe.posted_policy_cost == pytest.approx(0.02)
    assert harness.dedupe.usage == {
        "input_tokens": 200,
        "output_tokens": 10,
        "context_tokens": 200,
    }


@pytest.mark.asyncio
async def test_cost_without_new_items_still_posts_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cost that moves with no context post to ride is never held back."""
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        harness.status = {**harness.status, "total_cost_usd": 0.05}
        await harness.poll(client)

    assert harness.usage_posts[-1] == {
        "cumulative_cost_usd": pytest.approx(0.05),
        "policy_cost_usd": pytest.approx(0.05),
        "model": "claude-opus-4-8",
    }
    assert len(harness.usage_posts) == 3


@pytest.mark.asyncio
async def test_failed_merged_post_keeps_each_parts_own_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A failed merged post loses neither part: the cost goes up alone later in the
    same poll (its own backoff applies only if that post fails too), and the
    context usage retries on the next poll.
    """
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        harness.advance(cost=0.02, input_tokens=200)

        # Only the merged post fails; the cost-only post after it succeeds.
        original_handler = harness.handler
        failed: list[dict[str, Any]] = []

        def fail_merged(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if body.get("type") == "external_session_usage" and "context_tokens" in body["data"]:
                failed.append(body["data"])
                return httpx.Response(400, request=request)
            return original_handler(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(fail_merged), base_url="http://test"
        ) as failing_client:
            await harness.poll(failing_client)
        assert sorted(failed[0]) == [
            "context_tokens",
            "context_window",
            "cumulative_cost_usd",
            "input_tokens",
            "model",
            "output_tokens",
            "policy_cost_usd",
        ]
        assert harness.usage_posts[-1] == {
            "cumulative_cost_usd": pytest.approx(0.02),
            "policy_cost_usd": pytest.approx(0.02),
            "model": "claude-opus-4-8",
        }
        assert harness.dedupe.posted_cost == pytest.approx(0.02)
        assert harness.dedupe.cost_retry_failures == 0
        assert harness.dedupe.usage == {
            "input_tokens": 100,
            "output_tokens": 10,
            "context_tokens": 100,
        }

        # The next poll re-sends the context usage, fresh, with nothing new to merge.
        posted_before = len(harness.usage_posts)
        harness.append_assistant(200, 10)
        await harness.poll(client)

    assert harness.usage_posts[posted_before:] == [
        {
            "input_tokens": 200,
            "output_tokens": 10,
            "context_tokens": 200,
            "context_window": 200_000,
        }
    ]
    assert harness.dedupe.usage == {
        "input_tokens": 200,
        "output_tokens": 10,
        "context_tokens": 200,
    }


@pytest.mark.asyncio
async def test_cost_in_backoff_never_rides_the_context_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cost post waiting out a failure's backoff keeps that backoff."""
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        harness.dedupe.cost_retry_failures = 1
        harness.dedupe.cost_retry_not_before = forwarder.time.monotonic() + 60.0
        harness.advance(cost=0.02, input_tokens=200)
        await harness.poll(client)

    assert harness.usage_posts[2:] == [
        {
            "input_tokens": 200,
            "output_tokens": 10,
            "context_tokens": 200,
            "context_window": 200_000,
        }
    ]
    assert harness.dedupe.posted_cost == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_failed_cost_retry_waits_for_its_backoff_not_a_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    After a cost post fails, its retry is not pulled into a context post even once
    the backoff has passed; it goes alone, as today, and merging resumes after it.
    """
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        harness.dedupe.cost_retry_failures = 2
        harness.dedupe.cost_retry_not_before = 0.0
        harness.advance(cost=0.02, input_tokens=200)
        await harness.poll(client)
        assert [sorted(post) for post in harness.usage_posts[2:]] == [
            ["context_tokens", "context_window", "input_tokens", "output_tokens"],
            ["cumulative_cost_usd", "model", "policy_cost_usd"],
        ]
        assert harness.dedupe.cost_retry_failures == 0
        harness.advance(cost=0.03, input_tokens=300)
        await harness.poll(client)

    assert len(harness.usage_posts) == 5
    assert harness.usage_posts[-1]["policy_cost_usd"] == pytest.approx(0.03)
    assert harness.usage_posts[-1]["context_tokens"] == 300


@pytest.mark.asyncio
async def test_merged_body_over_the_size_cap_goes_as_two_posts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cost carrying many sub-agent estimates is sent apart from the context usage."""
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    many_children = {f"conv_child_{index:04d}": 0.001 for index in range(1000)}
    harness.subagent_state = forwarder.SubagentForwardState(
        subagents={
            "aaa": forwarder.SubagentEntry(subagent_id="aaa", child_conversation_id="conv_child")
        }
    )
    monkeypatch.setattr(forwarder, "_subagent_cost_estimates", lambda *_args: dict(many_children))
    monkeypatch.setattr(
        forwarder, "_session_cost_estimate", lambda **_kw: harness.status["total_cost_usd"]
    )
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        many_children["conv_child_0000"] = 0.002
        harness.advance(cost=0.02, input_tokens=200)
        await harness.poll(client)

    merged_size = len(
        json.dumps(
            {
                "type": "external_session_usage",
                "data": {**harness.usage_posts[2], **harness.usage_posts[3]},
            }
        ).encode("utf-8")
    )
    assert merged_size > forwarder._MERGED_USAGE_MAX_BODY_BYTES
    assert [sorted(post) for post in harness.usage_posts[2:]] == [
        ["context_tokens", "context_window", "input_tokens", "output_tokens"],
        ["cumulative_cost_usd", "model", "policy_cost_usd", "subagent_costs_usd"],
    ]


@pytest.mark.asyncio
async def test_merging_stops_once_an_ack_drops_the_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turning the feature off takes effect from the next acknowledgement."""
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        harness.ack = {"queued": False}
        harness.advance(cost=0.02, input_tokens=200)
        await harness.poll(client)
        assert len(harness.usage_posts) == 3, "this poll merged on the earlier mark"
        harness.advance(cost=0.03, input_tokens=300)
        await harness.poll(client)

    assert [sorted(post) for post in harness.usage_posts[3:]] == [
        ["context_tokens", "context_window", "input_tokens", "output_tokens"],
        ["cumulative_cost_usd", "model", "policy_cost_usd"],
    ]


@pytest.mark.asyncio
async def test_merged_post_tags_the_model_only_when_the_display_cost_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy-only cost move rides without the model tag, as the separate post did."""
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    harness.ack = {"queued": False, "merged_usage": True}
    harness.subagent_state = forwarder.SubagentForwardState(
        subagents={
            "aaa": forwarder.SubagentEntry(subagent_id="aaa", child_conversation_id="conv_child")
        }
    )
    policy = {"value": 0.01}
    monkeypatch.setattr(forwarder, "_subagent_cost_estimates", lambda *_args: {})
    monkeypatch.setattr(forwarder, "_session_cost_estimate", lambda **_kw: policy["value"])
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        # A sub-agent spends while the statusLine total stays frozen.
        policy["value"] = 0.04
        harness.append_assistant(200, 10)
        harness.status = {
            **harness.status,
            "current_usage": {"input_tokens": 200, "output_tokens": 10},
        }
        await harness.poll(client)

    assert harness.usage_posts[2:] == [
        {
            "input_tokens": 200,
            "output_tokens": 10,
            "context_tokens": 200,
            "context_window": 200_000,
            "policy_cost_usd": pytest.approx(0.04),
        }
    ]


async def _final_gauge_after_last_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, merged: bool
) -> list[dict[str, Any]]:
    """
    Run a turn whose final gauge lands after the poll that read its last item.

    :param tmp_path: Per-test directory for the bridge and transcript.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param merged: Whether the server's acknowledgements carry the merge mark.
    :returns: The usage bodies the poll after the gauge write sent, in order.
    """
    harness = _UsagePollHarness(tmp_path, monkeypatch)
    if merged:
        harness.ack = {"queued": False, "merged_usage": True}
    async with _usage_client(harness) as client:
        harness.advance(cost=0.01, input_tokens=100)
        await harness.poll(client)
        # The turn's last record lands; Claude has not rewritten the gauge yet.
        harness.append_assistant(200, 10)
        await harness.poll(client)
        harness.status = {
            **harness.status,
            "current_usage": {"input_tokens": 200, "output_tokens": 10},
            "total_cost_usd": 0.02,
        }
        before = len(harness.usage_posts)
        await harness.poll(client)
        after_gauge = harness.usage_posts[before:]
        # Nothing changes again, so later polls send nothing.
        await harness.poll(client)
        await harness.poll(client)
        assert len(harness.usage_posts) == before + len(after_gauge)
    return after_gauge


def _first_index(posts: list[dict[str, Any]], key: str, value: float) -> int:
    """
    Position of the first post whose ``key`` equals ``value``.

    :param posts: Usage bodies in send order.
    :param key: Body key, e.g. ``"context_tokens"``.
    :param value: Expected value, e.g. ``200``.
    :returns: The index in ``posts``.
    """
    return next(index for index, post in enumerate(posts) if post.get(key) == pytest.approx(value))


@pytest.mark.parametrize("merged", [False, True], ids=["separate", "merged"])
@pytest.mark.asyncio
async def test_final_gauge_after_the_last_item_posts_within_one_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """
    The turn's final context and cost both reach the server in the poll after the gauge
    write, with merging on or off.
    """
    posts = await _final_gauge_after_last_item(tmp_path, monkeypatch, merged=merged)

    _first_index(posts, "context_tokens", 200)
    _first_index(posts, "cumulative_cost_usd", 0.02)
    assert len(posts) == (1 if merged else 2)


@pytest.mark.asyncio
async def test_merged_final_cost_is_no_later_than_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With merging on, the final cost goes out no later in the poll than without it."""
    (tmp_path / "separate").mkdir()
    (tmp_path / "merged").mkdir()
    separate = await _final_gauge_after_last_item(tmp_path / "separate", monkeypatch, merged=False)
    merged = await _final_gauge_after_last_item(tmp_path / "merged", monkeypatch, merged=True)

    assert _first_index(merged, "cumulative_cost_usd", 0.02) <= _first_index(
        separate, "cumulative_cost_usd", 0.02
    )
    assert _first_index(merged, "context_tokens", 200) <= _first_index(
        separate, "context_tokens", 200
    )
