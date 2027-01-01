"""Usage tests for Claude-native forwarding."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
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
    from omnigent.harnesses.claude_native.status import normalize_status_payload

    window = {"used_percentage": 80, "resets_at": 2_000_000_000}
    cost = {"total_cost_usd": 0.25}
    payload = {
        "context_window": {"context_window_size": 200_000, "used_percentage": 3},
        "cost": cost,
        "rate_limits": {
            "five_hour": window,
            "seven_day": {"used_percentage": 40},
            "seven_day_opus": {"used_percentage": 30},
            "seven_day_sonnet": {"used_percentage": 20},
            "spend_limit": {"used_percentage": 15},
        },
    }
    monkeypatch.setattr(
        forwarder, "read_claude_context_state", lambda _bridge: normalize_status_payload(payload)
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
        # A window change alone waits for the next cost update.
        for total, used in [(0.25, 80), (0.50, 80), (0.50, 85), (0.75, 85)]:
            cost["total_cost_usd"] = total
            window["used_percentage"] = used
            await forwarder._forward_session_cost(
                client=client,
                session_id="conv_parent",
                bridge_dir=bridge_dir,
                parent_transcript_path=parent,
                subagent_state=forwarder.SubagentForwardState(subagents={}),
                dedupe=dedupe,
                cost_cache={},
            )
    weekly = [
        {"window_minutes": 10080, "used_percent": 40},
        {"window_minutes": 10080, "model": "Opus", "used_percent": 30},
        {"window_minutes": 10080, "model": "Sonnet", "used_percent": 20},
    ]
    # Both cost fields track the statusLine total when there are no sub-agents.
    assert posted == [
        {
            "cumulative_cost_usd": pytest.approx(0.25),
            "policy_cost_usd": pytest.approx(0.25),
            "rate_limits": [
                {"window_minutes": 300, "used_percent": 80, "resets_at": 2_000_000_000},
                *weekly,
            ],
        },
        {"cumulative_cost_usd": 0.5, "policy_cost_usd": 0.5},
        {
            "cumulative_cost_usd": 0.75,
            "policy_cost_usd": 0.75,
            "rate_limits": [
                {"window_minutes": 300, "used_percent": 85, "resets_at": 2_000_000_000},
                *weekly,
            ],
        },
    ]
    assert dedupe.posted_cost == pytest.approx(0.75)
    assert dedupe.posted_policy_cost == pytest.approx(0.75)


@pytest.mark.asyncio
async def test_forward_session_cost_backs_off_after_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    parent = tmp_path / "sess.jsonl"
    parent.write_text("parent", encoding="utf-8")
    limits = [{"used_percent": 70, "window_minutes": 300}]
    monkeypatch.setattr(
        forwarder,
        "read_claude_context_state",
        lambda _bridge: {"total_cost_usd": 0.25, "rate_limits": limits},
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
        assert dedupe.posted_rate_limits is None

        before_retry = requests.copy()
        await forwarder._forward_session_cost(**kwargs)
        assert requests == before_retry

        now["value"] = 105.0
        await forwarder._forward_session_cost(**kwargs)

    assert len(requests) == 2
    assert [json.loads(request.content)["data"]["rate_limits"] for request in requests] == [
        limits,
        limits,
    ]
    assert dedupe.posted_rate_limits == limits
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
