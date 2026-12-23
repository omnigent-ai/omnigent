"""Tests for AP's runner stream relay startup handshake."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from omnigent.entities import Conversation
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.scheduled_context import (
    SCHEDULED_RUN_HEADER,
    add_scheduled_run_header,
    current_scheduled_run,
    scheduled_run_scope,
)
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import (
    ServerActivity,
    SessionFacts,
    TurnEnded,
    TurnUsage,
    UsageTotals,
)
from omnigent.server.scheduled.telemetry import fire_stage
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.debug_log_helpers import capture_debug_rows
from tests.server._activity_capture import RecordingObserver, SelectiveObserver, TakesCall
from tests.server.helpers import SessionStreamCollector, start_session_stream_collector
from tests.server.test_factory_beta import make as beta_make

factory_app = beta_make

# Wall-clock ceiling for awaiting relay tasks / stream events. Generous on
# purpose: the relay runs as a background task on a shared, 8-worker xdist
# runner, and a tight budget (1-2s) times out under CPU contention while a
# passing test never waits this long.
_TASK_TIMEOUT_S = 10.0


class _HeartbeatStreamResponse:
    """
    Async context manager that mimics ``httpx.AsyncClient.stream``.

    :param release: Event that lets the fake stream finish after the
        ready heartbeat has been consumed.
    """

    def __init__(self, release: asyncio.Event, *, drop: bool = False) -> None:
        """
        Initialize the fake streaming response.

        :param release: Event used to unblock the stream tail.
        :param drop: Raise a transport error after the gate instead of
            ending the stream with ``[DONE]``.
        """
        self._release = release
        self._drop = drop

    async def __aenter__(self) -> _HeartbeatStreamResponse:
        """
        Enter the async stream context.

        :returns: This fake response.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """
        Exit the async stream context.

        :param exc_type: Exception type, if the stream exited with an
            exception.
        :param exc: Exception instance, if any.
        :param traceback: Exception traceback, if any.
        :returns: None.
        """
        del exc_type, exc, traceback

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        """
        Yield a ready heartbeat, then finish or drop after release.

        :yields: SSE text chunks in the same data-line shape the runner
            emits over HTTP.
        """
        yield 'data: {"type": "session.heartbeat"}\n\n'
        await self._release.wait()
        if self._drop:
            raise ConnectionError("tunnel closed before request completed")
        yield "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_runner_relay_ready_waits_for_runner_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Omnigent relay readiness is set only after the runner stream heartbeat.

    Production breakage this catches: accepting a user message after
    merely scheduling the relay task, before Omnigent has actually subscribed
    to runner output. A fast harness can otherwise complete before the
    relay is listening, producing a successful CLI run with empty
    stdout.
    """
    from omnigent.server.routes import sessions as sessions_module

    closed: list[bool] = []
    original_aiter_text = httpx.Response.aiter_text

    async def tracked_aiter_text(response, chunk_size=None):
        try:
            async for chunk in original_aiter_text(response, chunk_size):
                yield chunk
        finally:
            closed.append(True)

    # Observe the actual HTTP text generator while the real relay consumes it.
    monkeypatch.setattr(httpx.Response, "aiter_text", tracked_aiter_text)
    sessions_module._runner_relay_tasks.clear()
    release = asyncio.Event()
    requests: list[httpx.Request] = []
    occurrence = ScheduledRunLogContext(
        task_id="scheduled-task",
        run_id="scheduled-run",
        task_workspace_id=0,
        scheduled_at=1000,
        target="managed_sandbox",
        session_mode="new",
    )

    class HeartbeatStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            async for chunk in _HeartbeatStreamResponse(release).aiter_text():
                if release.is_set():
                    logging.getLogger("omnigent.server.relay_test").info(
                        "relay finished after delivery scope"
                    )
                yield chunk.encode()

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, stream=HeartbeatStream())

    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(respond),
        event_hooks={"request": [add_scheduled_run_header]},
    ) as runner:
        with capture_debug_rows("server") as rows:
            try:
                with scheduled_run_scope(occurrence), fire_stage("runner_start"):
                    handle = await sessions_module._ensure_runner_relay_ready(
                        "a7f039e9f1311474878eb7d4699c1013",
                        "runner_ready",
                        runner,
                        conversation_store=None,
                    )
                    assert current_scheduled_run() == occurrence
                    logging.getLogger("omnigent.server.relay_test").info(
                        "delivery caller retains stage"
                    )
                assert handle is not None
                assert handle.ready.is_set()
            finally:
                release.set()
                handle = sessions_module._runner_relay_tasks.get(
                    "a7f039e9f1311474878eb7d4699c1013"
                )
                if handle is not None:
                    await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
                    assert closed == [True]
                sessions_module._runner_relay_tasks.clear()

    ready_row = next(row for row in rows if row["event_name"] == "runner_stream_ready")
    assert ready_row["session_id"] == "a7f039e9f1311474878eb7d4699c1013"
    assert ready_row["attributes"]["runner_id"] == "runner_ready"
    assert ready_row["attributes"]["telemetry_schema"] == "runner_stream_recovery.v1"
    connected_row = next(row for row in rows if row["event_name"] == "runner_stream_connected")
    assert connected_row["attributes"]["telemetry_schema"] == "runner_stream_recovery.v1"
    assert not any(row["event_name"] == "runner_stream_recovered" for row in rows)
    [finished] = [row for row in rows if row["message"] == "relay finished after delivery scope"]
    assert finished["session_id"] == ready_row["session_id"]
    assert finished["attributes"]["runner_id"] == "runner_ready"
    [caller] = [row for row in rows if row["message"] == "delivery caller retains stage"]
    assert caller["attributes"]["run_id"] == occurrence.run_id
    assert caller["attributes"]["fire_stage"] == "runner_start"
    for row in (ready_row, connected_row, finished):
        assert row["attributes"].get("run_id") is None
        assert row["attributes"].get("task_id") is None
        assert row["attributes"].get("fire_stage") is None
    [request] = requests
    assert request.method == "GET"
    assert request.url.path == "/v1/sessions/a7f039e9f1311474878eb7d4699c1013/stream"
    assert request.url.params["accepts_inferred_status"] == "true"
    assert request.url.params["accepts_input_only_failures"] == "true"
    assert SCHEDULED_RUN_HEADER not in request.headers


class _ScriptedStreamResponse:
    """
    Async context manager mimicking ``httpx.AsyncClient.stream``.

    Emits the ready heartbeat, waits for the test's release gate, then
    replays a scripted turn (events as already-encoded SSE data lines)
    and closes with ``[DONE]``.

    :param release: Event the test sets once its stream collector is
        subscribed, so every scripted event fans out to it.
    :param events: SSE event payload dicts to emit after release, in
        order, e.g. ``[{"type": "response.in_progress", ...}]``.
    """

    def __init__(self, release: asyncio.Event, events: list[dict[str, Any]]) -> None:
        """
        Initialize the scripted streaming response.

        :param release: Event used to gate the scripted turn.
        :param events: Event payload dicts to emit after release.
        """
        self._release = release
        self._events = events

    async def __aenter__(self) -> _ScriptedStreamResponse:
        """
        Enter the async stream context.

        :returns: This fake response.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """
        Exit the async stream context.

        :param exc_type: Exception type, if the stream exited with an
            exception.
        :param exc: Exception instance, if any.
        :param traceback: Exception traceback, if any.
        :returns: None.
        """
        del exc_type, exc, traceback

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        """
        Yield the heartbeat, the gated scripted turn, then ``[DONE]``.

        :yields: SSE text chunks in the same data-line shape the runner
            emits over HTTP.
        """
        yield 'data: {"type": "session.heartbeat"}\n\n'
        await self._release.wait()
        for event in self._events:
            yield f"data: {json.dumps(event)}\n\n"
        yield "data: [DONE]\n\n"


class _ScriptedRunnerClient:
    """
    Fake runner client whose stream replays a scripted turn.

    :param release: Event that gates the scripted turn (set by the
        test once its collector is subscribed).
    :param events: SSE event payload dicts to emit after release.
    """

    def __init__(self, release: asyncio.Event, events: list[dict[str, Any]]) -> None:
        """
        Initialize the fake runner client.

        :param release: Event used to gate the scripted turn.
        :param events: Event payload dicts to emit after release.
        """
        self._release = release
        self._events = events

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _ScriptedStreamResponse:
        """
        Return the scripted streaming response.

        :param method: HTTP method, e.g. ``"GET"``.
        :param path: Request path, e.g.
            ``"/v1/sessions/4e92b5a0c0ee6db3f874f9c4a3f855a5/stream"``.
        :param timeout: Timeout object passed by the relay.
        :returns: Fake streaming response.
        """
        del method, path, timeout
        return _ScriptedStreamResponse(self._release, self._events)


@pytest.mark.parametrize(
    "wire",
    [
        "",
        "\n",
        "\n\n\n\n\n",
        "data: first\n\ndata: second\n\nunfinished\n",
        ": keepalive\n\nno data\n\ndata: {invalid}\n\n",
        'data: {"text": "\\n\\n and \u03bb"}\n\n',
        "data: first\r\n\r\ndata: second\n\n",
    ],
)
def test_runner_relay_framing_preserves_chunk_boundaries(wire: str) -> None:
    from omnigent.server.routes._sessions.orchestration import _runner_sse_frames

    expected = wire.split("\n\n")
    chunkings = [[wire[:split], "", wire[split:]] for split in range(len(wire) + 1)]
    chunkings.append(list(wire))
    for chunks in chunkings:
        fragments: list[str] = []
        frames = [frame for chunk in chunks for frame in _runner_sse_frames(chunk, fragments)]
        assert frames == expected[:-1]
        assert "".join(fragments) == expected[-1]


@pytest.mark.parametrize("chunk_size", [128, 4096])
@pytest.mark.asyncio
async def test_runner_relay_framing_search_is_linear(
    monkeypatch: pytest.MonkeyPatch, chunk_size: int
) -> None:
    """A fragmented large frame must not rescan its growing prefix on every chunk."""
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    searched_characters = 0

    class SearchCountingText(str):
        def __add__(self, other: str) -> SearchCountingText:
            return SearchCountingText(super().__add__(other))

        def __radd__(self, other: str) -> SearchCountingText:
            return SearchCountingText(other + str(self))

        def find(self, sub: str, start: int = 0) -> int:
            nonlocal searched_characters
            position = super().find(sub, start)
            searched_characters += (
                len(self) - start if position < 0 else position + len(sub) - start
            )
            return position

        def __contains__(self, sub: str) -> bool:
            return self.find(sub) >= 0

        def partition(self, sep: str) -> tuple[str, str, str]:
            self.find(sep)
            before, separator, after = super().partition(sep)
            return (
                SearchCountingText(before),
                SearchCountingText(separator),
                SearchCountingText(after),
            )

    wire = (
        "data: "
        + json.dumps({"type": "session.heartbeat", "padding": "x" * (256 * 1024)})
        + "\n\n"
        + "data: [DONE]\n\n"
    )

    async def fragmented_text(self: _ScriptedStreamResponse) -> AsyncIterator[str]:
        for offset in range(0, len(wire), chunk_size):
            yield SearchCountingText(wire[offset : offset + chunk_size])

    monkeypatch.setattr(_ScriptedStreamResponse, "aiter_text", fragmented_text)
    ready = asyncio.Event()
    await _relay_runner_stream_once(
        "framing-search",
        cast(httpx.AsyncClient, _ScriptedRunnerClient(asyncio.Event(), [])),
        conversation_store=None,  # type: ignore[arg-type]
        ready=ready,
    )
    assert ready.is_set()
    print(f"chunk_size={chunk_size} input_chars={len(wire)} searched_chars={searched_characters}")
    assert searched_characters <= 2 * len(wire)


@pytest.mark.asyncio
async def test_relay_forwards_deltas_without_status_or_item_work(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A burst of transient deltas needs neither status reads nor item conversion."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions import orchestration

    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    # Count the work directly so the budget doesn't depend on machine speed.
    status_reads = Mock(wraps=orchestration._session_status_cache.get)
    identity_reads = Mock(wraps=orchestration.input_attributes)
    conversions = Mock(wraps=orchestration._extract_persistent_item_from_sse)
    monkeypatch.setattr(orchestration._session_status_cache, "get", status_reads)
    monkeypatch.setattr(orchestration, "input_attributes", identity_reads)
    monkeypatch.setattr(orchestration, "_extract_persistent_item_from_sse", conversions)
    expected = [
        {"type": "response.reasoning_text.delta", "delta": "start"},
        {"type": "response.reasoning_summary_text.delta", "delta": "summary"},
        {"type": "response.function_call_output.delta", "call_id": "tool", "delta": "result"},
        {"type": "response.output_text.delta", "delta": "answer"},
        {"type": "response.output_text.delta", "message_id": "msg", "index": 0, "delta": "end"},
    ]
    release = asyncio.Event()
    release.set()
    # A replayed native chunk must still pass through the stream's deduplication.
    runner = _ScriptedRunnerClient(release, [*expected, expected[-1]])
    async with contextlib.aclosing(session_stream.subscribe(session_id, ready_event={})) as live:
        await anext(live)
        await orchestration._relay_runner_stream_once(
            session_id, cast(httpx.AsyncClient, runner), store
        )
        session_stream.close(session_id)
        assert [event async for event in live] == expected
    assert not store.list_items(session_id).data
    status_reads.assert_not_called()
    identity_reads.assert_not_called()
    conversions.assert_not_called()


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
@pytest.mark.asyncio
async def test_subagent_activity_waits_for_final_idle_after_buffered_turns(
    db_uri: str, outcome: str
) -> None:
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(
        parent_conversation_id=parent.id, title="researcher:Auth audit"
    )
    release = asyncio.Event()
    release.set()
    parent_events = [
        {"type": "response.in_progress", "response": {"id": "parent-turn", "model": "test"}},
        {"type": "response.output_text.delta", "delta": "I will ask a researcher."},
        {"type": "session.created", "child_session_id": child.id},
        {"type": "session.created", "child_session_id": child.id},
    ]
    await _relay_runner_stream_once(
        parent.id,
        _ScriptedRunnerClient(release, parent_events),
        store,  # type: ignore[arg-type]
    )
    initial = store.list_items(parent.id).data
    assert [item.type for item in initial] == ["message", "resource_event"]
    assert initial[1].data.resource == {"title": "Auth audit"}

    child_events = [
        {"type": "response.in_progress", "response": {"id": "first", "model": "test"}},
        {"type": "response.completed", "response": {"id": "first"}},
        {"type": "response.in_progress", "response": {"id": "second", "model": "test"}},
        {"type": "response.output_text.delta", "delta": "Finished the full task."},
        {"type": f"response.{outcome}", "response": {"id": "second"}},
        {"type": "session.status", "status": "failed" if outcome == "failed" else "idle"},
        {"type": "session.status", "status": "failed" if outcome == "failed" else "idle"},
    ]
    await _relay_runner_stream_once(
        child.id,
        _ScriptedRunnerClient(release, child_events),
        store,  # type: ignore[arg-type]
    )
    items = store.list_items(parent.id, type="resource_event").data
    assert [item.data.event_type for item in items] == [
        "session.subagent.delegated",
        "session.subagent.returned",
    ]
    assert items[-1].data.resource["status"] == outcome


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "incomplete"])
@pytest.mark.asyncio
async def test_relay_counts_the_usage_of_every_turn_end(db_uri: str, outcome: str) -> None:
    """A turn's usage counts in the session's usage however the turn ends.

    A turn that fails or is stopped made its model calls too, so the relay adds
    the usage on every terminal response as it does on ``response.completed``,
    and publishes the new totals to the live badge and the parent's subtree badge.
    Only a completed turn replaces the context-window labels.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    session = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    store.set_labels(session.id, {"omnigent.last_context_tokens": "1000"})
    release = asyncio.Event()
    release.set()
    usage = {
        "input_tokens": 300,
        "output_tokens": 40,
        "total_tokens": 340,
        "context_tokens": 45678,
        "model": "claude-sonnet-5",
        "cost_usd": 0.25,
    }
    events = [
        {"type": "response.in_progress", "response": {"id": "turn", "model": "test"}},
        {
            "type": f"response.{outcome}",
            "response": {"id": "turn", "status": outcome, "usage": usage},
        },
        {"type": "session.status", "status": "failed" if outcome == "failed" else "idle"},
    ]

    async def next_usage_event(collector: SessionStreamCollector) -> dict[str, Any] | None:
        for _ in range(50):
            event = await collector.next_event()
            if event["type"] == "session.usage":
                return event
        return None

    collector = await start_session_stream_collector(session.id)
    parent_collector = await start_session_stream_collector(parent.id)
    try:
        await _relay_runner_stream_once(
            session.id,
            _ScriptedRunnerClient(release, events),
            store,  # type: ignore[arg-type]
        )
        usage_event = await next_usage_event(collector)
        parent_usage_event = await next_usage_event(parent_collector)
    finally:
        await collector.stop()
        await parent_collector.stop()
        session_stream.close(session.id)
        session_stream.close(parent.id)

    refreshed = store.get_conversation(session.id)
    assert refreshed is not None
    assert refreshed.session_usage.get("input_tokens") == 300
    assert refreshed.session_usage.get("output_tokens") == 40
    assert usage_event is not None, "the turn end published no session.usage event"
    assert usage_event["total_cost_usd"] == 0.25
    assert usage_event["usage_by_model"]["claude-sonnet-5"]["input_tokens"] == 300
    completed = outcome == "completed"
    assert refreshed.labels.get("omnigent.last_context_tokens") == (
        "45678" if completed else "1000"
    )
    assert ("context_tokens" in usage_event) is completed
    parent_row = store.get_conversation(parent.id)
    assert parent_row is not None
    assert parent_row.session_usage.get("input_tokens") is None
    assert parent_usage_event is not None, "the parent's subtree badge was not updated"
    assert parent_usage_event["total_cost_usd"] == 0.25


@pytest.mark.parametrize(
    ("harness", "wrapper", "native"),
    [
        ("claude-native", None, True),
        ("codex-native", None, True),
        (None, "claude-code-native-ui", True),
        ("auto", "claude-code-native-ui", True),
        ("claude-sdk", "claude-code-native-ui", False),
        ("claude-sdk", None, False),
        (None, None, False),
    ],
)
@pytest.mark.parametrize(
    ("outcome", "status"),
    [("completed", "idle"), ("failed", "failed"), ("cancelled", "idle"), ("completed", "failed")],
)
@pytest.mark.asyncio
async def test_subagent_activity_uses_effective_harness_for_runner_completion(
    db_uri: str, harness: str | None, wrapper: str | None, native: bool, outcome: str, status: str
) -> None:
    """Native prompt delivery cannot finish a child; errors and SDK results can."""
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        harness_override=harness,
        labels={"omnigent.wrapper": wrapper} if wrapper is not None else {},
    )
    release = asyncio.Event()
    release.set()
    await _relay_runner_stream_once(
        child.id,
        _ScriptedRunnerClient(
            release,
            [
                {"type": "response.in_progress", "response": {"id": "runner-turn"}},
                {"type": f"response.{outcome}", "response": {"id": "runner-turn"}},
                {"type": "session.status", "status": status},
                {"type": "session.status", "status": status},
            ],
        ),
        store,
    )
    notices = store.list_items(parent.id, type="resource_event").data
    if native and outcome == "completed" and status == "idle":
        assert notices == []
    else:
        assert len(notices) == 1
        assert notices[0].data.event_type == "session.subagent.returned"
        assert notices[0].data.resource_id == child.id
        assert notices[0].data.resource["status"] == ("failed" if status == "failed" else outcome)


@pytest.mark.asyncio
async def test_relay_persists_acp_reported_model(db_uri: str) -> None:
    """An ACP report lands on ``reported_model`` and leaves the user's pinned request alone.

    ``session.model`` is also the first event the relay publishes for the turn.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    sessions_module._runner_relay_tasks.clear()
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    store.update_conversation(conv.id, harness_override="grok", model_override="claude-opus-5")
    release = asyncio.Event()
    fake_runner = _ScriptedRunnerClient(
        release,
        [
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_grok_model",
                    "model": "polly",
                    "usage": {"model": "grok-4.6"},
                },
            }
        ],
    )

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            conv.id,
            "runner_grok_model",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,
        )
        assert handle is not None
        collector = await start_session_stream_collector(conv.id)
        release.set()

        model_event = await collector.next_event()
        assert model_event["type"] == "session.model"
        assert model_event["conversation_id"] == conv.id
        assert model_event["model"] == "grok-4.6"
        # Reports and requests are separate roles: the harness's report lands
        # on ``reported_model`` (the display authority) and must not touch the
        # user's ``model_override`` request.
        refreshed = store.get_conversation(conv.id)
        assert refreshed.reported_model == "grok-4.6"
        assert refreshed.model_override == "claude-opus-5"
    finally:
        release.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(conv.id)
        if handle is not None:
            await asyncio.wait_for(handle.task, timeout=1.0)
        sessions_module._runner_relay_tasks.clear()
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_relay_text_flush_publishes_persisted_item(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The relay's text flush publishes the persisted message to live clients.

    Scaffold harnesses stream assistant text only as id-less
    ``output_text.delta`` events; the relay buffers and persists the text
    on the terminal event. The flush must then publish a
    ``response.output_item.done`` carrying the store-assigned item id —
    ordered BEFORE the terminal ``response.completed`` — so live clients
    can stamp the id onto the already-rendered streamed block.

    Production breakage this catches: reverting ``_flush_relay_text`` to
    persist-only. The rendered block then stays id-less for the rest of
    the page lifetime, and the web client's itemId-keyed reconnect
    reconciliation splices the persisted copy in next to it as a
    duplicate bubble (the fork-to-relay-agent duplicate-response bug).
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    boundaries = []

    async def captured_end(*args, **kwargs):
        boundaries.append((args, kwargs))

    monkeypatch.setattr(orchestration, "notify_stored_turn_end", captured_end)
    sessions_module._runner_relay_tasks.clear()
    store = SqlAlchemyConversationStore(db_uri)
    # agent_id=None: the relay never reads the agent row, and a real id
    # would need an agents-table row to satisfy the FK.
    conv = store.create_conversation()
    session_id = conv.id

    response_id = "resp_relay_flush_1"
    turn_events: list[dict[str, Any]] = [
        {
            "type": "response.in_progress",
            "response": {"id": response_id, "model": "debby"},
        },
        # Scaffold-style deltas: no message_id, so no per-message
        # output_item.done ever arrives from the runner itself.
        {"type": "response.output_text.delta", "delta": "Hello "},
        {"type": "response.output_text.delta", "delta": "world."},
        # No usage field: keeps the terminal event off the
        # cost-accumulation path, which this test doesn't exercise.
        {
            "type": "response.completed",
            "response": {"id": response_id, "model": "debby"},
        },
    ]
    release = asyncio.Event()
    fake_runner = _ScriptedRunnerClient(release, turn_events)

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_relay_flush",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,
        )
        assert handle is not None

        # Subscribe BEFORE releasing the scripted turn so every relay
        # publish deterministically fans out to the collector.
        collector = await start_session_stream_collector(session_id)
        release.set()

        # Drain the live stream up to the terminal event, recording the
        # event-type order. session_stream suppresses nothing here (the
        # session has no native in-flight messages), so the collector
        # sees exactly what a connected web/TUI client would.
        seen_types: list[str] = []
        done_events: list[dict[str, Any]] = []
        while not seen_types or seen_types[-1] != "response.completed":
            event = await collector.next_event()
            seen_types.append(event["type"])
            if event["type"] == "response.output_item.done":
                done_events.append(event)

        # The persisted assistant message reached the store with the
        # full joined delta text. If missing, the flush never persisted.
        items = store.list_items(session_id).data
        messages = [item for item in items if item.type == "message"]
        assert len(messages) == 1, (
            f"Expected exactly one persisted assistant message, got "
            f"{[item.type for item in items]}. Zero means the terminal "
            f"flush didn't persist; more means a segment double-persisted."
        )
        persisted = messages[0]
        assert len(boundaries) == 1
        assert boundaries[0][1]["last_item_id"] == persisted.id

        # Exactly one output_item.done was published, carrying the
        # store-assigned id and the full text. Zero means the flush is
        # persist-only again (the duplicate-bubble regression); a
        # mismatched id means clients can never reconcile the rendered
        # block against GET /items.
        assert len(done_events) == 1, (
            f"Expected exactly one response.output_item.done on the live "
            f"stream, saw {len(done_events)} in {seen_types}."
        )
        published_item = done_events[0]["item"]
        assert published_item["id"] == persisted.id
        assert published_item["response_id"] == response_id
        assert published_item["role"] == "assistant"
        # Content equality proves the published event carries the same
        # text the deltas streamed — what clients dedupe against.
        assert published_item["content"] == [{"type": "output_text", "text": "Hello world."}]

        # Ordering: the done event must precede response.completed so the
        # client's streamed text section is still open when the id lands
        # (after the terminal event the reducer has closed the block and
        # the id can no longer be stamped onto it).
        assert seen_types.index("response.output_item.done") < seen_types.index(
            "response.completed"
        ), f"output_item.done published after the terminal event: {seen_types}"
    finally:
        release.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None:
            await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_output_free_failure_captures_input_before_queued_hooks_run(
    factory_app: Any, db_uri: str
) -> None:
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.runtime import session_stream
    from omnigent.server import session_hooks
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    app, _, _, session_id = await factory_app("factory", opted_in=True)
    store = SqlAlchemyConversationStore(db_uri)

    def append_input(text: str):
        return store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="input",
                    data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
                )
            ],
        )[0]

    first = append_input("Please check this")
    entered, release_hook = threading.Event(), threading.Event()
    ended = []

    def record_end(event):
        ended.append(event)
        entered.set()
        assert release_hook.wait(timeout=_TASK_TIMEOUT_S)

    runtime = app.state.factory
    remove = runtime.on_turn_end(record_end, enabled=lambda: True)
    release_stream = asyncio.Event()
    release_stream.set()
    try:
        await _relay_runner_stream_once(
            session_id,
            _ScriptedRunnerClient(
                release_stream,
                [
                    {"type": "response.in_progress", "response": {"id": "failed-turn"}},
                    {"type": "response.failed", "response": {"id": "failed-turn"}},
                ],
            ),  # type: ignore[arg-type]
            store,
        )
        assert await asyncio.to_thread(entered.wait, _TASK_TIMEOUT_S)
        append_input("The next turn must stay excluded")
        release_hook.set()
        assert await asyncio.to_thread(session_hooks.flush_session_hooks, budget(5.0))
        assert len(ended) == 1 and ended[0].status == "failed"
        assert ended[0].conversation.next_position == store.transcript_boundary_after_item(
            session_id, first.id
        )
    finally:
        release_hook.set()
        remove()
        session_stream.close(session_id)


def test_context_labels_from_turn_usage_shapes() -> None:
    """The label builder is in-process-only and degrades gracefully.

    * ``context_tokens`` + a resolvable model → both labels.
    * a turn with no ``context_tokens`` → empty (native harnesses post their
      own usage, so this path must not double-write their labels).
    * ``context_tokens`` but an unknown/blank model → numerator only (the ring
      simply won't render without a denominator, rather than guessing one).
    """
    from omnigent.llms.context_window import get_model_context_window
    from omnigent.server.routes.sessions import _context_labels_from_turn_usage

    both = _context_labels_from_turn_usage({"context_tokens": 1234, "model": "claude-sonnet-5"})
    assert both["omnigent.last_context_tokens"] == "1234"
    assert both["omnigent.last_context_window"] == str(get_model_context_window("claude-sonnet-5"))

    # No window-fill signal → no labels (native external_session_usage owns it).
    assert _context_labels_from_turn_usage({"input_tokens": 10, "output_tokens": 5}) == {}
    assert _context_labels_from_turn_usage({}) == {}

    # A negative/invalid count is not a real fill signal.
    negative = _context_labels_from_turn_usage({"context_tokens": -1, "model": "claude-sonnet-5"})
    assert negative == {}

    # Numerator without a resolvable model → tokens only.
    no_model = _context_labels_from_turn_usage({"context_tokens": 42})
    assert no_model == {"omnigent.last_context_tokens": "42"}


@pytest.mark.asyncio
async def test_relay_persists_context_window_labels_for_inprocess_turn(db_uri: str) -> None:
    """
    An in-process turn's usage fills the context-window indicator.

    A claude-sdk (or any in-process) turn reports ``context_tokens`` (window
    fill) and its observed ``model`` on ``response.completed``. The relay must
    persist both context labels — ``omnigent.last_context_tokens`` (numerator)
    and ``omnigent.last_context_window`` (denominator, resolved from the
    model's window) — and publish them on the live ``session.usage`` event, so
    the web context ring renders live AND survives a reload/snapshot. Before
    this, only the claude-native external_session_usage POST wrote those
    labels, leaving a model-unpinned claude-sdk session with no ring.
    """
    from omnigent.llms.context_window import get_model_context_window
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    sessions_module._runner_relay_tasks.clear()
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()
    session_id = conv.id

    # Denominator is the observed model's catalog window, computed the same way
    # the relay does (the resolved value varies with catalog availability, so
    # derive it rather than hard-coding a token count).
    expected_window = get_model_context_window("claude-sonnet-5")

    response_id = "resp_ctx_ring_1"
    # The observed model (a full id, not a bare alias) is what the SDK reports.
    turn_events: list[dict[str, Any]] = [
        {"type": "response.in_progress", "response": {"id": response_id, "model": "jarvis"}},
        {
            "type": "response.completed",
            "response": {
                "id": response_id,
                "model": "jarvis",
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "total_tokens": 1200,
                    "context_tokens": 45678,
                    "model": "claude-sonnet-5",
                },
            },
        },
    ]
    release = asyncio.Event()
    fake_runner = _ScriptedRunnerClient(release, turn_events)

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_relay_ctx_ring",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        release.set()

        # Drain to the session.usage event carrying the context fields.
        usage_event: dict[str, Any] | None = None
        for _ in range(50):
            event = await collector.next_event()
            if event["type"] == "session.usage" and "context_tokens" in event:
                usage_event = event
                break
        assert usage_event is not None, "no session.usage event carried context_tokens"
        assert usage_event["context_tokens"] == 45678
        assert usage_event["context_window"] == expected_window

        # Labels are persisted (durable across reload/snapshot).
        refreshed = store.get_conversation(session_id)
        assert refreshed is not None
        assert refreshed.labels.get("omnigent.last_context_tokens") == "45678"
        assert refreshed.labels.get("omnigent.last_context_window") == str(expected_window)
    finally:
        release.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None:
            await asyncio.wait_for(handle.task, timeout=1.0)
        sessions_module._runner_relay_tasks.clear()
        session_stream.close(session_id)


class _TunnelCloseStreamResponse:
    """
    Async context manager that raises ``ConnectionError`` mid-stream.

    Emits the ready heartbeat, waits for a gate, then raises
    ``ConnectionError`` to simulate a ws-tunnel drop.

    :param gate: Event the test sets once its collector is subscribed,
        so the error fires after the collector can observe it.
    """

    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate

    async def __aenter__(self) -> _TunnelCloseStreamResponse:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        yield 'data: {"type": "session.heartbeat"}\n\n'
        await self._gate.wait()
        raise ConnectionError("tunnel closed before request completed")


class _TunnelCloseRunnerClient:
    """Fake runner client whose stream drops with ``ConnectionError``.

    :param gate: Event that gates the error (set by the test once
        its stream collector is subscribed).
    """

    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _TunnelCloseStreamResponse:
        del method, path, timeout
        return _TunnelCloseStreamResponse(self._gate)


@pytest.mark.parametrize("failure_path", ["relay", "sweep", "sweep_after_restart"])
@pytest.mark.parametrize("terminal_response", [False, True])
@pytest.mark.asyncio
async def test_relay_publishes_failed_status_on_tunnel_close(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_path: str,
    terminal_response: bool,
) -> None:
    """A confirmed disconnect persists one Failed notice even without child output."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail
    from omnigent.server.subagent_activity import record_subagent_activity

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    events = [{"type": "response.in_progress", "response": {"id": "child-turn"}}]
    if terminal_response:
        events.append({"type": "response.completed", "response": {"id": "child-turn"}})
    fake_runner = (
        _ScriptedThenDropRunnerClient([f"data: {json.dumps(event)}\n\n" for event in events], gate)
        if failure_path == "relay"
        else _ScriptedRunnerClient(gate, events)
    )
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(parent_conversation_id=parent.id, title="researcher:Audit")
    session_id = child.id
    await record_subagent_activity(session_id, "delegated", store)
    sessions_module._session_status_cache[session_id] = "running"

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_tunnel_close",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,
        )
        assert handle is not None

        # Subscribe BEFORE releasing the error so the published
        # session.status event fans out to the collector.
        collector = await start_session_stream_collector(session_id)
        gate.set()

        # The relay task should finish quickly after the ConnectionError.
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        if failure_path != "relay":
            if failure_path == "sweep_after_restart":
                sessions_module._session_active_response_cache.pop(session_id, None)
            await sessions_module._mark_runner_sessions_offline(
                [child], ErrorDetail(code="runner_disconnected", message="Disconnected"), store
            )

        # Wait for the failed-status event to arrive at the collector.
        event = await asyncio.wait_for(collector.queue.get(), timeout=_TASK_TIMEOUT_S)
        while event.get("type") != "session.status":
            event = await asyncio.wait_for(collector.queue.get(), timeout=_TASK_TIMEOUT_S)
        assert event.get("status") == "failed"
        assert event["error"]["code"] == "runner_disconnected"
        items = store.list_items(parent.id).data
        assert [item.data.event_type for item in items] == [
            "session.subagent.delegated",
            "session.subagent.returned",
        ]
        assert items[-1].data.resource == {"title": "Audit", "status": "failed"}
        await record_subagent_activity(
            session_id,
            "returned",
            store,
            status="failed",
            turn_id=child.id if failure_path == "sweep_after_restart" else "child-turn",
        )
        assert len(store.list_items(parent.id).data) == 2
        if failure_path == "relay":
            record = next(
                r
                for r in caplog.records
                if getattr(r, "event_name", None) == "runner_stream_disconnected"
            )
            assert record.session_id == session_id
            assert record.attributes["intentional_stop"] is False
            assert record.attributes["cached_session_status"] == "running"
            assert record.attributes["decision"] == "failed_mid_turn"
            assert record.exc_info is not None
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_active_response_cache.pop(session_id, None)
        session_stream.close(session_id)


class _RecordingLabelStore:
    """Minimal store for disconnect labels, live status, and runner liveness.

    :param runner_liveness: Canned runner bindings and heartbeats used to
        simulate a runner live on another replica.
    """

    def __init__(
        self,
        *,
        live_status: str = "idle",
        runner_liveness: dict[str, tuple[str | None, int | None]] | None = None,
    ) -> None:
        self.labels: dict[str, dict[str, str]] = {}
        self.live_status = live_status
        self._runner_liveness = runner_liveness or {}

    def set_labels(self, conversation_id: str, updates: dict[str, str]) -> None:
        self.labels.setdefault(conversation_id, {}).update(updates)

    def get_runner_liveness(self, conversation_id: str) -> tuple[str | None, int | None] | None:
        return self._runner_liveness.get(conversation_id)

    def get_conversation(self, conversation_id: str) -> Conversation:
        """Return a conversation-shaped object exposing the read fields.

        ``.labels`` is read by the recovery guard, ``.live_status`` by the
        mid-turn check when the in-memory status cache is cold.
        """
        return Conversation(
            id=conversation_id,
            root_conversation_id=conversation_id,
            created_at=0,
            updated_at=0,
            labels=dict(self.labels.get(conversation_id, {})),
            live_status=self.live_status,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("new_turn_without_identity", [False, True])
async def test_relay_captures_failure_agent_without_reusing_prior_turn_identity(
    new_turn_without_identity: bool,
) -> None:
    """A status-only failure retains its own turn's name, never a prior turn's."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    session_id = "c08158bd064c4f32b4e435414a936711"
    events: list[dict[str, Any]] = [
        {"type": "session.status", "status": "running"},
        {"type": "response.in_progress", "response": {"id": "resp_one", "model": "nessie"}},
    ]
    if new_turn_without_identity:
        events.append({"type": "session.status", "status": "running"})
    events.append(
        {
            "type": "session.status",
            "status": "failed",
            "error": {"code": "executor_error", "message": "Harness stopped."},
        }
    )
    gate = asyncio.Event()
    gate.set()
    store = _RecordingLabelStore()
    try:
        await sessions_module._relay_runner_stream(
            session_id,
            _ScriptedRunnerClient(gate, events),  # type: ignore[arg-type]
            store,  # type: ignore[arg-type]
        )
        error = sessions_module._last_task_error_from_labels(store.labels[session_id])
        assert error is not None
        assert error.get("agent_name") == (None if new_turn_without_identity else "nessie")
        assert error["message"] == "Harness stopped."
    finally:
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_persists_disconnect_error_labels_on_tunnel_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A tunnel close mid-turn persists the ``runner_disconnected`` cause as labels.

    Option B: a runner that merely disconnected must be distinguishable
    from a genuine task failure. The relay-fed status cache only carries a
    generic ``failed``, so the disconnect cause is preserved as durable
    ``last_task_error`` labels — these survive into snapshots and child
    summaries, letting the UI render a "Disconnected" pill (not red
    "Failed"). The code must be ``runner_disconnected`` so the UI can
    branch on it before the generic failed path.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _TunnelCloseRunnerClient(gate)
    store = _RecordingLabelStore()
    session_id = "82fe36b7ca1bfb567bfbcce4eaa487a1"
    # Only an interrupted turn is failed by the drop, so put one in flight.
    sessions_module._session_status_cache[session_id] = "running"

    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_tunnel_close_labels",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()

        # The relay task should finish quickly after the ConnectionError.
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        persisted = store.labels.get(session_id)
        assert persisted is not None, "disconnect did not persist failure labels"
        assert persisted[sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY] == "runner_disconnected"
        # The message is non-empty so the projection surfaces a typed
        # ``last_task_error`` (both code and message are required there).
        assert persisted[sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY]

        # The persisted labels project back to a code-preserving
        # ``last_task_error`` — proving the disconnect cause is NOT
        # collapsed into an indistinguishable generic failure.
        projected = sessions_module._last_task_error_from_labels(persisted)
        assert projected == {
            "code": "runner_disconnected",
            "message": "Runner disconnected unexpectedly.",
        }
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_runner_recovery_clears_persisted_disconnect_error_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Runner recovery drops the persisted ``runner_disconnected`` labels.

    A disconnect persists durable ``last_task_error`` labels so an
    ongoing disconnect still projects a "Disconnected" pill after reload.
    But recovery goes through ``_publish_runner_recovered_status`` — it
    flips the cached ``failed`` back to ``idle`` without a ``running``
    edge, so nothing else clears those labels. Without clearing them here,
    a healthy reconnected-to-idle session keeps reporting
    ``runner_disconnected`` and the Subagents panel keeps the grey dot.
    This asserts recovery clears the labels so the projection returns
    ``None`` again.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _TunnelCloseRunnerClient(gate)
    store = _RecordingLabelStore()
    session_id = "51af098ee822b1a024acb911f3cdf297"
    # A turn in flight, so the drop below is a genuine interruption and the
    # relay persists the labels this test then asserts recovery clears.
    sessions_module._session_status_cache[session_id] = "running"

    try:
        # Disconnect first: the relay persists the runner_disconnected
        # labels and marks the status cache "failed".
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_recovery_labels",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        persisted = store.labels.get(session_id)
        assert persisted is not None
        assert sessions_module._last_task_error_from_labels(persisted) == {
            "code": "runner_disconnected",
            "message": "Runner disconnected unexpectedly.",
        }
        assert sessions_module._session_status_cache.get(session_id) == "failed"

        # Recovery: a successful runner rebind / session-init flips the
        # cached failed back to idle and must drop the durable labels.
        await sessions_module._publish_runner_recovered_status(
            session_id,
            store,  # type: ignore[arg-type]
        )

        assert sessions_module._session_status_cache.get(session_id) == "idle"
        cleared = store.labels.get(session_id)
        assert cleared is not None
        # Both label values are emptied, so the projection collapses back
        # to None — no more runner_disconnected, so no "Disconnected" pill.
        assert cleared[sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY] == ""
        assert cleared[sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY] == ""
        assert sessions_module._last_task_error_from_labels(cleared) is None
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_suppresses_disconnect_error_on_intentional_stop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A user-initiated Stop drops the tunnel quietly, not as a failure.

    Stopping a host-spawned session tears down its runner tunnel on
    purpose, which makes the relay hit the same ``ConnectionError`` path a
    genuine runner death takes. The Stop handler marks the session in
    ``_intentional_stop_sessions`` first, so the relay must resolve to a
    quiet ``idle`` (no ``runner_disconnected`` status, no persisted error
    labels) rather than rendering "Error · runner_disconnected".
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _TunnelCloseRunnerClient(gate)
    store = _RecordingLabelStore()
    session_id = "b7c1e2d3f4a5968778695a4b3c2d1e0f"

    collector = None
    try:
        # Simulate the Stop handler: mark the intentional teardown before
        # the tunnel drops.
        sessions_module._intentional_stop_sessions[session_id] = "runner_intentional_stop"

        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_intentional_stop",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None

        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        # The relay publishes a quiet idle, never a runner_disconnected failure.
        event = await asyncio.wait_for(collector.queue.get(), timeout=_TASK_TIMEOUT_S)
        assert event.get("type") == "session.status"
        assert event.get("status") == "idle"
        assert event.get("error") is None

        # The marker is one-shot: consumed by the disconnect handler.
        assert session_id not in sessions_module._intentional_stop_sessions
        record = next(
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "runner_stream_disconnected"
        )
        assert record.session_id == session_id
        assert record.attributes["intentional_stop"] is True
        assert record.attributes["cached_session_status"] is None
        assert record.attributes["decision"] == "intentional_stop"

        # No durable runner_disconnected label persists, so snapshots and
        # child summaries stay clean.
        persisted = store.labels.get(session_id)
        assert persisted is not None
        assert sessions_module._last_task_error_from_labels(persisted) is None
    finally:
        gate.set()
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


class _ScriptedThenDropStreamResponse:
    """Async stream that emits scripted SSE frames, then raises ``ConnectionError``.

    Unlike ``_ScriptedStreamResponse`` (which closes cleanly with
    ``[DONE]``), this replays scripted frames and then drops the tunnel so
    the relay hits its disconnect handler after processing them.

    :param frames: Ready-to-send ``data: ...`` frames yielded in order
        before the tunnel drop.
    :param gate: Event the test sets once subscribed, gating the frames and
        the drop so the collector observes every scripted frame.
    """

    def __init__(
        self, frames: list[str], gate: asyncio.Event, connection: dict[str, object] | None = None
    ) -> None:
        self._frames = frames
        self._gate = gate
        self.extensions = {"omnigent_runner_connection": connection}

    async def __aenter__(self) -> _ScriptedThenDropStreamResponse:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        # The heartbeat comes first so the caller's readiness wait resolves,
        # then everything else waits for the gate: a frame yielded before the
        # test subscribes would be published to nobody, making assertions on
        # the relayed events scheduler-dependent.
        yield 'data: {"type": "session.heartbeat"}\n\n'
        await self._gate.wait()
        for frame in self._frames:
            yield frame
        raise ConnectionError("tunnel closed before request completed")


class _ScriptedThenDropRunnerClient:
    """Fake runner client whose stream replays scripted frames then drops."""

    def __init__(
        self, frames: list[str], gate: asyncio.Event, connection: dict[str, object] | None = None
    ) -> None:
        self._frames = frames
        self._gate = gate
        self.extensions = {"omnigent_runner_connection": connection}

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _ScriptedThenDropStreamResponse:
        del method, path, timeout
        return _ScriptedThenDropStreamResponse(
            self._frames, self._gate, self.extensions["omnigent_runner_connection"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("intentional", [False, True])
@pytest.mark.parametrize("bare", [False, True])
async def test_relay_preserves_failure_reported_during_intentional_teardown(
    monkeypatch: pytest.MonkeyPatch,
    intentional: bool,
    bare: bool,
) -> None:
    """A failure arriving after stop intent keeps its status and durable details."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    session_id = "aa251103f45c42da8b471d1f6b12b54a"
    runner_id = "runner-failing-during-stop"
    error = {"code": "native_turn_error", "message": "Harness failed before teardown."}
    event = {
        "type": "session.status",
        "status": "failed",
        "error": error,
        "failure_context": {
            "failure_id": "err_synthetic_relay",
            "failure_source": "native_terminal_start",
            "exception_type": "RuntimeError",
            "exception_cause_type": "ReadTimeout",
            "native_launch_code_origin": "omnigent.runner.native.orchestration.launch:42",
            "origin": "forged",
        },
    }
    gate = asyncio.Event()
    if bare:
        event.pop("error")
        event.pop("failure_context")
    runner = _ScriptedThenDropRunnerClient(
        [f"data: {json.dumps(event)}\n\n"],
        gate,
        {
            "runner_id": runner_id,
            "runner_version": "0.20.0",
            "connection_id": "conn_old",
            "generation": 17,
        },
    )
    store = _RecordingLabelStore(live_status="running")
    sessions_module._session_status_cache[session_id] = "running"
    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            runner_id,
            runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        if intentional:
            sessions_module._intentional_stop_sessions[session_id] = runner_id
        with capture_debug_rows("server") as rows:
            gate.set()
            await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        [failure] = [r for r in rows if r["event_name"] == "session_turn_failed"]
        attrs = failure["attributes"]
        assert isinstance(attrs, dict)
        if not bare:
            assert attrs["failure_id"] == "err_synthetic_relay"
            assert attrs["exception_cause_type"] == "ReadTimeout"
            assert attrs["native_launch_code_origin"].endswith(".launch:42")
        assert attrs["origin"] == "relayed_runner_status"
        assert attrs["failure_wire_code"] == ("missing" if bare else "present")
        assert attrs["failure_wire_message"] == ("missing" if bare else "present")
        assert attrs["failure_wire_context"] == ("missing" if bare else "present")
        assert attrs["failure_connection_source"] == "relay_stream"
        assert attrs["failure_runner_version"] == "0.20.0"
        assert attrs["failure_connection_id"] == "conn_old"
        assert attrs["failure_connection_generation"] == "17"

        status = await asyncio.wait_for(collector.queue.get(), timeout=_TASK_TIMEOUT_S)
        assert status["type"] == "session.status"
        assert status["status"] == "failed"
        assert sessions_module._session_status_cache.get(session_id) == "failed"
        if not bare:
            assert status["error"]["code"] == error["code"]
            persisted = sessions_module._last_task_error_from_labels(store.labels[session_id])
            assert persisted is not None
            assert persisted["code"] == error["code"]
            assert persisted["message"] == error["message"]
        assert session_id not in sessions_module._intentional_stop_sessions
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.pop(session_id, None)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("mark_before_rebind", [True, False])
async def test_relay_ignores_stop_intent_for_a_different_runner(
    monkeypatch: pytest.MonkeyPatch, mark_before_rebind: bool
) -> None:
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    session_id = "rebound-stop-session"
    gate = asyncio.Event()
    store = _RecordingLabelStore()
    sessions_module._session_status_cache[session_id] = "running"
    if mark_before_rebind:
        sessions_module._intentional_stop_sessions[session_id] = "runner-old"
    handle = await sessions_module._ensure_runner_relay_ready(
        session_id,
        "runner-new",
        _TunnelCloseRunnerClient(gate),  # type: ignore[arg-type]
        conversation_store=store,  # type: ignore[arg-type]
    )
    assert handle is not None
    try:
        assert session_id not in sessions_module._intentional_stop_sessions
        if not mark_before_rebind:
            # A late old-runner teardown cannot apply to the new relay either.
            sessions_module._intentional_stop_sessions[session_id] = "runner-old"
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        assert sessions_module._session_status_cache[session_id] == "failed"
        error = sessions_module._last_task_error_from_labels(store.labels[session_id])
        assert error is not None
        assert error["code"] == "runner_disconnected"
    finally:
        gate.set()
        handle.task.cancel()
        await asyncio.gather(handle.task, return_exceptions=True)
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_cancelled_old_relay_preserves_replacement_runner_stop() -> None:
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    session_id = "replacement-stop-session"
    old_gate, new_gate = asyncio.Event(), asyncio.Event()
    store = _RecordingLabelStore()
    old_handle = await sessions_module._ensure_runner_relay_ready(
        session_id,
        "runner-old",
        _TunnelCloseRunnerClient(old_gate),  # type: ignore[arg-type]
        conversation_store=store,  # type: ignore[arg-type]
    )
    assert old_handle is not None
    new_handle = sessions_module._ensure_runner_relay(
        session_id,
        "runner-new",
        _TunnelCloseRunnerClient(new_gate),  # type: ignore[arg-type]
        conversation_store=store,  # type: ignore[arg-type]
    )
    assert new_handle is not None
    sessions_module._intentional_stop_sessions[session_id] = "runner-new"
    try:
        await asyncio.wait_for(
            asyncio.gather(old_handle.task, return_exceptions=True), timeout=_TASK_TIMEOUT_S
        )
        assert sessions_module._intentional_stop_sessions.get(session_id) == "runner-new"
        new_gate.set()
        await asyncio.wait_for(new_handle.task, timeout=_TASK_TIMEOUT_S)
        assert sessions_module._session_status_cache[session_id] == "idle"
        assert sessions_module._last_task_error_from_labels(store.labels[session_id]) is None
    finally:
        old_gate.set()
        new_gate.set()
        new_handle.task.cancel()
        await asyncio.gather(new_handle.task, return_exceptions=True)
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("live_status", ["waiting", "running", "idle"])
async def test_relay_same_turn_running_preserves_intentional_stop(
    monkeypatch: pytest.MonkeyPatch,
    live_status: str,
) -> None:
    """Resuming work or PTY activity during teardown must keep stop intent."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    session_id = "child-resuming-during-stop"
    runner_id = "runner-intentional-stop"
    gate = asyncio.Event()
    frames = ['data: {"type": "session.status", "status": "running"}\n\n']
    store = _RecordingLabelStore(live_status=live_status)
    sessions_module._session_status_cache[session_id] = live_status
    sessions_module._intentional_stop_sessions[session_id] = runner_id
    collector = None
    handle = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            runner_id,
            _ScriptedThenDropRunnerClient(frames, gate),  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        statuses = [
            await collector.next_event(timeout=_TASK_TIMEOUT_S),
            await collector.next_event(timeout=_TASK_TIMEOUT_S),
        ]
        assert not any(event.get("status") == "failed" for event in statuses), statuses
        assert statuses[-1].get("status") == "idle"
        assert sessions_module._session_status_cache[session_id] == "idle"
        assert sessions_module._last_task_error_from_labels(store.labels[session_id]) is None
        assert session_id not in sessions_module._intentional_stop_sessions
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        if handle is not None:
            handle.task.cancel()
            await asyncio.gather(handle.task, return_exceptions=True)
        sessions_module._runner_relay_tasks.pop(session_id, None)
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("earlier_stop", "outcome"),
    [
        ("none", "acknowledged"),
        ("rolled_back", "acknowledged"),
        ("retained", "acknowledged"),
        ("retained", "timeout"),
        ("retained", "rejected"),
        ("retained", "rejected_while_running"),
    ],
)
async def test_relay_terminal_observation_tracks_stop_attempt(
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    earlier_stop: str,
    outcome: str,
) -> None:
    """A new Stop resets terminal observation, while rejection restores old intent."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.helpers import _HostRunnerStopAttempt

    dispatched = asyncio.Event()
    acknowledgement = asyncio.Event()

    async def stop_host(*_args: object, attempt: _HostRunnerStopAttempt) -> bool:
        attempt.dispatched = True
        dispatched.set()
        if outcome == "rejected_while_running":
            await acknowledgement.wait()
        attempt.rejected = outcome.startswith("rejected")
        return outcome == "acknowledged"

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.0)
    monkeypatch.setattr(sessions_module, "_stop_session_host_runner", stop_host)
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    session_id = child.id
    runner_id = "runner-stop-after-terminal"
    for row in (parent, child):
        store.set_runner_id(row.id, runner_id)
        store.set_session_live_status(row.id, "waiting")
        sessions_module._session_status_cache[row.id] = "waiting"
    if earlier_stop != "none":
        sessions_module._intentional_stop_sessions[session_id] = runner_id
    gate = asyncio.Event()
    runner = _ScriptedThenDropRunnerClient([], gate)
    response = _ScriptedThenDropStreamResponse([], gate)
    stop_task: asyncio.Task[bool] | None = None

    async def stream_events() -> AsyncIterator[str]:
        nonlocal stop_task

        yield 'data: {"type": "session.heartbeat"}\n\n'
        await gate.wait()
        yield 'data: {"type": "response.cancelled"}\n\n'
        if earlier_stop == "rolled_back":
            sessions_module._intentional_stop_sessions.pop(session_id, None)
        stop_task = asyncio.create_task(
            orchestration._stop_host_runner_intentionally(
                parent.id, "host", runner_id, None, store
            )
        )
        if outcome == "rejected_while_running":
            await asyncio.wait_for(dispatched.wait(), timeout=_TASK_TIMEOUT_S)
            yield 'data: {"type": "session.status", "status": "running"}\n\n'
            acknowledgement.set()
        acknowledged = await asyncio.wait_for(stop_task, timeout=_TASK_TIMEOUT_S)
        assert acknowledged is (outcome == "acknowledged")
        if outcome != "rejected_while_running":
            assert sessions_module._intentional_stop_sessions.get(session_id) == runner_id
            yield 'data: {"type": "session.status", "status": "running"}\n\n'
        raise ConnectionError("intentional runner teardown")

    monkeypatch.setattr(response, "aiter_text", stream_events)
    monkeypatch.setattr(runner, "stream", lambda *_args, **_kwargs: response)
    collector = None
    handle = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            runner_id,
            runner,  # type: ignore[arg-type]
            conversation_store=store,
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        statuses = []
        while not collector.queue.empty():
            statuses.append(collector.queue.get_nowait())
        persisted = store.get_conversation(session_id)
        assert persisted is not None
        error = sessions_module._last_task_error_from_labels(persisted.labels)
        failed = [event for event in statuses if event.get("status") == "failed"]
        if outcome.startswith("rejected"):
            assert failed and failed[-1]["error"]["code"] == "runner_disconnected", statuses
            assert sessions_module._session_status_cache[session_id] == "failed"
            assert error is not None and error["code"] == "runner_disconnected"
        else:
            assert not failed, statuses
            assert any(event.get("status") == "idle" for event in statuses), statuses
            assert sessions_module._session_status_cache[session_id] == "idle"
            assert error is None
    finally:
        gate.set()
        acknowledgement.set()
        if collector is not None:
            await collector.stop()
        if handle is not None:
            handle.task.cancel()
            await asyncio.gather(handle.task, return_exceptions=True)
        if stop_task is not None:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        sessions_module._runner_relay_tasks.pop(session_id, None)
        for row in (parent, child):
            sessions_module._intentional_stop_sessions.pop(row.id, None)
            sessions_module._session_status_cache.pop(row.id, None)
            session_stream.close(row.id)


@pytest.mark.asyncio
async def test_relay_running_edge_clears_stale_intentional_stop_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A new turn after a Stop must not suppress a later genuine disconnect.

    The relay task is long-lived and reused across turns, and the marker
    set is module-level. A Stop typically emits a terminal
    ``response.cancelled`` (which clears the interrupt fence) before any
    tunnel drop, and a stop that never drops the tunnel leaves the marker
    set. The next turn's ``running`` edge must clear the marker — fence
    membership is already gone — so that a genuine runner death during that
    later turn still surfaces ``runner_disconnected`` rather than being
    silently downgraded to a quiet idle.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    # Terminal stop event clears the fence, then a new turn's running edge
    # must clear the stale intentional-stop marker, then the tunnel drops.
    frames = [
        'data: {"type": "response.cancelled"}\n\n',
        'data: {"type": "session.status", "status": "running"}\n\n',
    ]
    fake_runner = _ScriptedThenDropRunnerClient(frames, gate)
    store = _RecordingLabelStore()
    session_id = "c9d2f3a4b5061728394a5b6c7d8e9f01"

    collector = None
    try:
        # A prior Stop left both markers set (terminal event will clear the
        # fence; the marker must survive to the running edge, then clear).
        sessions_module._interrupt_fenced_sessions.add(session_id)
        sessions_module._intentional_stop_sessions[session_id] = "runner_stale_marker"

        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_stale_marker",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None

        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        # The running edge cleared the marker, so the subsequent tunnel drop
        # is treated as a GENUINE disconnect: failed + runner_disconnected.
        statuses = []
        while not collector.queue.empty():
            statuses.append(await collector.queue.get())
        failed = [e for e in statuses if e.get("status") == "failed"]
        assert failed, f"expected a failed status, saw {statuses}"
        assert failed[-1]["error"]["code"] == "runner_disconnected"

        # And the disconnect cause persisted as durable labels.
        persisted = store.labels.get(session_id)
        assert persisted is not None
        assert sessions_module._last_task_error_from_labels(persisted) == {
            "code": "runner_disconnected",
            "message": "Runner disconnected unexpectedly.",
        }
    finally:
        gate.set()
        sessions_module._interrupt_fenced_sessions.discard(session_id)
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prior_error_code", "expect_cleared"),
    [
        ("runner_disconnected", True),
        ("agent_error", False),
    ],
)
async def test_relay_completion_idle_clears_only_a_disconnect_failure(
    monkeypatch: pytest.MonkeyPatch,
    prior_error_code: str,
    expect_cleared: bool,
) -> None:
    """
    The runner's completion ``idle`` clears a stale ``runner_disconnected`` failure.

    A false disconnect fail (the tunnel dropped, but the runner kept working
    and reconnected) lands the cache on ``failed``. When the runner then
    finishes the turn its ``idle`` edge must be honored and the disconnect
    labels cleared; otherwise the sticky-failed rule swallows the completion
    and the red card stays until the next user message. A genuine task
    failure with any other code must stay sticky, exactly as before.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    frames = ['data: {"type": "session.status", "status": "idle"}\n\n']
    fake_runner = _ScriptedThenDropRunnerClient(frames, gate)
    store = _RecordingLabelStore(live_status="idle")
    session_id = "d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6"
    store.set_labels(
        session_id,
        {
            sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY: prior_error_code,
            sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "prior failure",
        },
    )
    sessions_module._session_status_cache[session_id] = "failed"

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_completion_idle",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        statuses = []
        while not collector.queue.empty():
            statuses.append(await collector.queue.get())
        idle_edges = [e for e in statuses if e.get("status") == "idle"]
        persisted = sessions_module._last_task_error_from_labels(store.labels[session_id])
        if expect_cleared:
            assert sessions_module._session_status_cache.get(session_id) == "idle", (
                f"completion idle was swallowed by the sticky-failed rule; saw {statuses}"
            )
            assert idle_edges, f"no idle edge reached the stream; saw {statuses}"
            assert persisted is None, f"disconnect labels survived recovery: {persisted}"
        else:
            assert sessions_module._session_status_cache.get(session_id) == "failed", (
                f"a genuine {prior_error_code} failure was downgraded to idle; saw {statuses}"
            )
            assert persisted is not None and persisted["code"] == prior_error_code
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_forwards_the_background_agents_a_waiting_edge_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Claude turn waiting on its background agent keeps the agents for the stream and snapshot.

    The next edge (here the agent finishing) drops them.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    agent = {"id": "a1", "type": "subagent", "status": "running", "description": "Audit"}
    edges = [
        {"type": "session.status", "status": "waiting", "background_agents": [agent, "junk"]},
        {"type": "session.status", "status": "idle"},
    ]
    fake_runner = _ScriptedThenDropRunnerClient(
        [f"data: {json.dumps(edge)}\n\n" for edge in edges], gate
    )
    store = _RecordingLabelStore(live_status="idle")
    session_id = "a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2"
    sessions_module._session_status_cache[session_id] = "idle"
    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_background_agent",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        gate.set()

        waiting = await collector.next_event()
        assert waiting["status"] == "waiting"
        assert waiting["background_agents"] == [{**agent, "command": None}]
        settled = await collector.next_event()
        assert settled["status"] == "idle"
        assert "background_agents" not in settled
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        assert sessions_module._session_background_agents_cache.get(session_id) is None
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_background_agents_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("server_status", ["idle", "failed", "running"])
@pytest.mark.parametrize("blocked_on", ["terminal prompt", None], ids=["raise", "clear"])
async def test_relay_applies_an_inferred_reason_only_to_a_running_turn(
    monkeypatch: pytest.MonkeyPatch, server_status: str, blocked_on: str | None
) -> None:
    """
    A pane-inferred edge cannot reopen a turn a hook already closed.

    The server publishes a Stop or StopFailure hook's status before forwarding
    it to the runner, so the runner can still infer a reason in that gap.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    edge: dict[str, object] = {"type": "session.status", "status": "running", "inferred": True}
    if blocked_on is not None:
        edge["blocked_on"] = blocked_on
    fake_runner = _ScriptedThenDropRunnerClient([f"data: {json.dumps(edge)}\n\n"], gate)
    store = _RecordingLabelStore(live_status=server_status)
    session_id = "e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7"
    if server_status == "failed":
        store.set_labels(
            session_id,
            {
                sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY: "agent_error",
                sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "prior failure",
            },
        )
    sessions_module._session_status_cache[session_id] = server_status

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_inferred_reason",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        if server_status == "running":
            event = await collector.next_event()
            assert (event.get("status"), event.get("blocked_on")) == ("running", blocked_on)
        else:
            await collector.assert_no_event(within=0.2)
            assert sessions_module._session_status_cache.get(session_id) == server_status
        if server_status == "failed":
            persisted = sessions_module._last_task_error_from_labels(store.labels[session_id])
            assert persisted is not None and persisted["code"] == "agent_error"
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["idle", "failed"])
@pytest.mark.parametrize("blocked_on", ["terminal prompt", None], ids=["raise", "clear"])
async def test_completion_racing_an_inferred_reason_stays_final(
    monkeypatch: pytest.MonkeyPatch, completion: str, blocked_on: str | None
) -> None:
    """
    A hook closing the turn after the relay handles an inferred reason keeps the last word.

    The ordinary path's failure-label write is gated, so an inferred edge sent down that
    path lets the hook land mid-write and is then published over the completion.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    label_writes: list[ErrorDetail | None] = []
    label_write_started = asyncio.Event()
    release_label_write = asyncio.Event()

    async def gated_label_write(
        _session_id: str, error: ErrorDetail | None, _store: object, **_kwargs: object
    ) -> None:
        label_writes.append(error)
        label_write_started.set()
        await release_label_write.wait()

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._persist_session_status_error_labels",
        gated_label_write,
    )
    sessions_module._runner_relay_tasks.clear()
    release = asyncio.Event()
    edge: dict[str, Any] = {"type": "session.status", "status": "running", "inferred": True}
    if blocked_on is not None:
        edge["blocked_on"] = blocked_on
    fake_runner = _ScriptedRunnerClient(release, [edge])
    session_id = "f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8"
    sessions_module._session_status_cache[session_id] = "running"

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_inferred_race",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=_RecordingLabelStore(live_status="running"),  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        release.set()
        write_started = asyncio.ensure_future(label_write_started.wait())
        await asyncio.wait(
            {handle.task, write_started},
            timeout=_TASK_TIMEOUT_S,
            return_when=asyncio.FIRST_COMPLETED,
        )
        write_started.cancel()
        # The hook lands during a gated label write, or after the relay ends without one.
        sessions_module._publish_status(
            session_id,
            completion,
            ErrorDetail(code="agent_error", message="hook failure")
            if completion == "failed"
            else None,
        )
        release_label_write.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        statuses = []
        while len(statuses) < 2:
            event = await collector.next_event()
            if event.get("type") == "session.status":
                statuses.append((event.get("status"), event.get("blocked_on")))
        assert statuses == [("running", blocked_on), (completion, None)]
        assert sessions_module._session_status_cache.get(session_id) == completion
        assert label_writes == []
    finally:
        release.set()
        release_label_write.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


class _RegisteredRunnerHttpErrorClient:
    """Fake runner client whose transport says the runner is present but every stream open fails.

    Models a connected tunnel whose ``GET /stream`` keeps returning an HTTP
    error: the relay must keep its interval backoff here, because the
    runner-absence waiter resolves immediately for a registered runner.
    """

    class _Transport:
        async def wait_for_runner(self, timeout_s: float) -> bool:
            del timeout_s
            return True

    def __init__(self, gate: asyncio.Event) -> None:
        self.calls = 0
        self._gate = gate
        self._transport = self._Transport()

    def stream(self, method: str, path: str, *, timeout: Any) -> Any:
        del method, path, timeout
        self.calls += 1
        if self.calls == 1:
            # First open: heartbeat so the relay reports ready, then drop.
            return _ScriptedThenDropStreamResponse([], self._gate)
        request = httpx.Request("GET", "http://runner/v1/sessions/x/stream")
        response = httpx.Response(503, request=request)
        raise httpx.HTTPStatusError("503", request=request, response=response)


@pytest.mark.asyncio
async def test_relay_backs_off_when_a_registered_runner_rejects_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A registered runner that rejects the stream gets interval retries, not a storm.

    The relay parks on runner re-registration during an outage. For a runner
    that is still registered, that wait returns at once, so an HTTP error from
    a healthy tunnel must fall back to the interval sleep or the relay would
    re-open the stream as fast as the loop turns.
    """
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.5,
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._RELAY_RETRY_INTERVAL_S",
        0.1,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _RegisteredRunnerHttpErrorClient(gate)
    store = _RecordingLabelStore(live_status="idle")
    session_id = "e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_http_error_storm",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        # 0.5s grace / 0.1s interval bounds the attempts to a handful; a
        # storm makes hundreds.
        assert fake_runner.calls <= 8, (
            f"relay re-opened the stream {fake_runner.calls} times against a registered "
            "runner within a 0.5s grace: the runner-absence wait is short-circuiting the backoff"
        )
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_relay_survives_a_failed_recovery_read_and_keeps_delivering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A database error while clearing a disconnect failure must not kill the relay.

    The completion-idle recovery reads the conversation row to confirm the
    failure is a ``runner_disconnected``. The relay supervisor only handles
    transport loss, so an unguarded read error would end the relay task and
    silently drop every later runner event for the session. The recovery must
    fail soft: keep the existing ``failed`` status and keep streaming.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    # Completion idle (triggers the recovery read), then a new turn's running edge.
    frames = [
        'data: {"type": "session.status", "status": "idle"}\n\n',
        'data: {"type": "session.status", "status": "running"}\n\n',
    ]
    fake_runner = _ScriptedThenDropRunnerClient(frames, gate)
    store = _RecordingLabelStore(live_status="idle")
    session_id = "f1e2d3c4b5a6978877665544332211aa"
    store.set_labels(
        session_id,
        {
            sessions_module._LAST_TASK_ERROR_CODE_LABEL_KEY: "runner_disconnected",
            sessions_module._LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "prior disconnect",
        },
    )
    sessions_module._session_status_cache[session_id] = "failed"
    monkeypatch.setattr(
        store,
        "get_conversation",
        lambda conversation_id: (_ for _ in ()).throw(RuntimeError("db blip")),
    )

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_recovery_read_fails",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        statuses = []
        while not collector.queue.empty():
            statuses.append(await collector.queue.get())
        running = [e for e in statuses if e.get("status") == "running"]
        assert running, (
            "the running edge after the failed recovery read never reached the stream: "
            f"the relay died on the read error; saw {statuses}"
        )
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_stays_quiet_when_runner_leaves_an_idle_session(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A runner leaving an idle session is not an error.

    A host going away (asleep, restarted, ``omnigent host`` stopped) drops
    the tunnel of every session bound to it, including ones that finished
    their last turn hours ago. The relay used to fail all of them, so those
    sessions rendered a red "The connection to the host dropped
    unexpectedly" banner over a transcript where nothing had been
    interrupted. Scripts a completed turn (``running`` then ``idle``) before
    the drop and asserts the relay publishes no failure and persists no
    error labels — the disconnect surfaces through liveness instead.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    frames = [
        'data: {"type": "session.status", "status": "running"}\n\n',
        'data: {"type": "session.status", "status": "idle"}\n\n',
    ]
    fake_runner = _ScriptedThenDropRunnerClient(frames, gate)
    store = _RecordingLabelStore()
    session_id = "1e2d3c4b5a69788796a5b4c3d2e1f0a9"

    collector = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_idle_disconnect",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None

        collector = await start_session_stream_collector(session_id)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        # Wait for each edge rather than draining a snapshot: the quiet path
        # publishes nothing and awaits nothing, so the relay task can finish
        # before the collector's pump is ever scheduled.
        statuses: list[dict[str, Any]] = []
        while len([e for e in statuses if e.get("type") == "session.status"]) < 2:
            statuses.append(await asyncio.wait_for(collector.queue.get(), timeout=_TASK_TIMEOUT_S))
        assert [e.get("status") for e in statuses if e.get("type") == "session.status"] == [
            "running",
            "idle",
        ], f"expected only the scripted turn edges, saw {statuses}"

        # The session stays idle: no failed edge for the sidebar badge, and
        # no durable labels for the snapshot to project as a last_task_error
        # (which is what synthesizes the transcript's error block on reload).
        # The cache is written only by ``_publish_status``, so ``idle`` here
        # also proves no failure edge followed the scripted ones.
        assert sessions_module._session_status_cache.get(session_id) == "idle"
        assert sessions_module._last_task_error_from_labels(store.labels[session_id]) is None
        record = next(
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "runner_stream_disconnected"
        )
        assert record.session_id == session_id
        assert record.attributes["intentional_stop"] is False
        assert record.attributes["cached_session_status"] == "idle"
        assert record.attributes["decision"] == "idle_no_failure"
    finally:
        gate.set()
        if collector is not None:
            await collector.stop()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_fails_mid_turn_session_from_the_row_when_the_cache_is_cold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A cold status cache falls back to the row, so a restart keeps the failure.

    The in-memory status cache is per-replica and empty after a restart, but
    the relay is re-established for sessions that were mid-turn when the
    server went down (a deploy). Reading only the cache would classify that
    session as idle and swallow a real interruption, leaving the turn hung
    with no error. The durable ``live_status`` on the row is the fallback,
    matching ``_mark_runner_sessions_offline_impl``.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    # No status frames: the relay never caches an edge, exactly as after a
    # restart. The row carries the mid-turn state instead.
    fake_runner = _ScriptedThenDropRunnerClient([], gate)
    store = _RecordingLabelStore(live_status="running")
    session_id = "0f9e8d7c6b5a49382716253445362718"

    try:
        assert sessions_module._session_status_cache.get(session_id) is None

        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_cold_cache",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None

        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert sessions_module._session_status_cache.get(session_id) == "failed"
        persisted = sessions_module._last_task_error_from_labels(store.labels[session_id])
        assert persisted is not None
        assert persisted["code"] == "runner_disconnected"
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "adopted_status", "later_lookup", "live_status", "decision", "status_source"),
    [
        ("sub_agent", "idle", "missing", None, "idle_no_failure", "relay_snapshot"),
        ("sub_agent", "idle", "error", None, "idle_no_failure", "relay_snapshot"),
        ("sub_agent", "running", "error", None, "failed_mid_turn", "relay_snapshot"),
        ("sub_agent", "waiting", "missing", None, "failed_mid_turn", "relay_snapshot"),
        ("sub_agent", None, "missing", None, "unknown_no_failure", "unknown"),
        ("sub_agent", "idle", "running", None, "failed_mid_turn", "persisted"),
        ("sub_agent", "idle", "waiting", None, "failed_mid_turn", "persisted"),
        ("sub_agent", "running", "idle", None, "idle_no_failure", "persisted"),
        ("sub_agent", "idle", "idle", "running", "failed_mid_turn", "cache"),
        ("sub_agent", "running", "running", "idle", "idle_no_failure", "cache"),
        # A native mirror's saved status can read mid-turn after its last idle
        # edge, and its parent's runtime owns the turn: only the cache fails it.
        ("mirror", "running", "error", None, "subagent_unobserved", "relay_snapshot"),
        ("mirror", "waiting", "missing", None, "subagent_unobserved", "relay_snapshot"),
        ("mirror", None, "missing", None, "unknown_no_failure", "unknown"),
        ("mirror", "idle", "running", None, "subagent_unobserved", "persisted"),
        ("mirror", "idle", "idle", "running", "failed_mid_turn", "cache"),
        # A top-level session's saved mid-turn status still reports the drop.
        ("default", "running", "error", None, "failed_mid_turn", "relay_snapshot"),
        ("default", "idle", "running", None, "failed_mid_turn", "persisted"),
        ("default", None, "error", None, "unknown_no_failure", "unknown"),
        ("default", None, "missing", None, "unknown_no_failure", "unknown"),
        ("default", None, "error", "running", "failed_mid_turn", "cache"),
        ("default", None, "error", "waiting", "failed_mid_turn", "cache"),
    ],
)
async def test_relay_disconnect_status_after_adoption(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    adopted_status: str | None,
    later_lookup: str,
    live_status: str | None,
    decision: str,
    status_source: str,
) -> None:
    """Saved adoption state is a fallback; newer state still decides interruptions."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    # ``default`` binds an unrelated top-level session the same way.
    child = store.create_conversation(
        kind="default" if kind == "default" else "sub_agent",
        parent_conversation_id=None if kind == "default" else parent.id,
        runner_id="runner_adopted",
    )
    if kind == "mirror":
        store.set_labels(child.id, {"omnigent.wrapper": "claude-code-native-ui-subagent"})
    if adopted_status is not None:
        store.set_session_live_status(child.id, adopted_status)
    snapshot = store.get_conversation(child.id)
    assert snapshot is not None
    gate = asyncio.Event()
    frames = (
        [f'data: {{"type": "session.status", "status": "{live_status}"}}\n\n']
        if live_status is not None
        else []
    )
    runner = _ScriptedThenDropRunnerClient(frames, gate)
    get_conversation = store.get_conversation
    lookup_attempted = False

    def disconnect_lookup(conversation_id: str) -> Conversation | None:
        nonlocal lookup_attempted
        if conversation_id == child.id and not lookup_attempted:
            # Fail only the disconnect read so genuine failures can still fan out.
            lookup_attempted = True
            if later_lookup == "error":
                raise RuntimeError("status lookup unavailable")
            if later_lookup == "missing":
                return None
        return get_conversation(conversation_id)

    handle = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            child.id,
            child.runner_id,
            runner,  # type: ignore[arg-type]
            store,
            conversation=snapshot,
        )
        assert handle is not None
        assert sessions_module._session_status_cache.get(child.id) is None
        if later_lookup not in {"missing", "error"}:
            store.set_session_live_status(child.id, later_lookup)
        monkeypatch.setattr(store, "get_conversation", disconnect_lookup)

        with capture_debug_rows("server") as rows:
            gate.set()
            await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        refreshed = get_conversation(child.id)
        assert refreshed is not None
        error = sessions_module._last_task_error_from_labels(refreshed.labels)
        if decision == "failed_mid_turn":
            assert sessions_module._session_status_cache[child.id] == "failed"
            assert error is not None and error["code"] == "runner_disconnected"
            if kind != "default":
                items = store.list_items(parent.id).data
                assert len(items) == 1 and items[0].data.resource["status"] == "failed"
        else:
            assert sessions_module._session_status_cache.get(child.id) != "failed"
            assert error is None
            assert store.list_items(parent.id).data == []
            assert not any(row["event_name"] == "session_turn_failed" for row in rows)
            if decision == "subagent_unobserved":
                assert refreshed.live_status in {"running", "waiting"}
        logged = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert logged["attributes"]["status_source"] == status_source
        assert logged["attributes"]["decision"] == decision
        if adopted_status is not None:
            assert logged["attributes"]["snapshot_session_status"] == adopted_status
    finally:
        gate.set()
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await handle.task
        sessions_module._session_status_cache.pop(child.id, None)
        session_stream.close(child.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expect_failed"),
    [
        ("wrong_session", False),
        ("wrong_runner", False),
        ("rebind", False),
        ("caller_mutation", False),
        ("healthy_reuse", False),
    ],
)
async def test_relay_adoption_snapshot_lifetime(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expect_failed: bool,
) -> None:
    """The fallback belongs to one relay binding, independent of caller mutations."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner_original")
    store.set_session_live_status(conv.id, "idle")
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    if scenario == "wrong_session":
        snapshot.id = "another_session"
    elif scenario == "wrong_runner":
        snapshot.runner_id = "another_runner"
    gate = asyncio.Event()
    runner = _TunnelCloseRunnerClient(gate)
    get_conversation = store.get_conversation
    lookup_attempted = False

    def missing_disconnect_lookup(conversation_id: str) -> Conversation | None:
        nonlocal lookup_attempted
        if conversation_id == conv.id and not lookup_attempted:
            lookup_attempted = True
            return None
        return get_conversation(conversation_id)

    handle = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            conv.id,
            conv.runner_id,
            runner,  # type: ignore[arg-type]
            store,
            conversation=snapshot,
        )
        assert handle is not None
        if scenario == "rebind":
            original = handle
            store.replace_runner_id(conv.id, "runner_replacement")
            handle = await sessions_module._ensure_runner_relay_ready(
                conv.id,
                "runner_replacement",
                runner,  # type: ignore[arg-type]
                store,
                conversation=snapshot,
            )
            assert handle is not None and handle is not original
            with contextlib.suppress(asyncio.CancelledError):
                await original.task
        elif scenario in {"caller_mutation", "healthy_reuse"}:
            snapshot.live_status = "running"
            if scenario == "healthy_reuse":
                reused = await sessions_module._ensure_runner_relay_ready(
                    conv.id,
                    conv.runner_id,
                    runner,  # type: ignore[arg-type]
                    store,
                    conversation=snapshot,
                )
                assert reused is handle
        if scenario in {"wrong_session", "wrong_runner", "rebind"}:
            assert handle.status_snapshot is None
        else:
            assert handle.status_snapshot is not None
            assert handle.status_snapshot.live_status == "idle"
        monkeypatch.setattr(store, "get_conversation", missing_disconnect_lookup)
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        assert lookup_attempted
        assert (sessions_module._session_status_cache.get(conv.id) == "failed") == expect_failed
    finally:
        gate.set()
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await handle.task
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_path", ["relay", "sweep"])
@pytest.mark.parametrize("lookup_result", ["found", "missing", "error"])
@pytest.mark.parametrize(
    ("persisted_status", "arriving_status", "expect_failed"),
    [("running", "idle", False), ("idle", "running", True), ("idle", "waiting", True)],
)
async def test_disconnect_uses_status_arriving_during_lookup(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure_path: str,
    lookup_result: str,
    persisted_status: str,
    arriving_status: str,
    expect_failed: bool,
) -> None:
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    store.set_session_live_status(child.id, persisted_status)
    snapshot = store.get_conversation(child.id)
    assert snapshot is not None
    read_started = asyncio.Event()
    release_read = threading.Event()
    loop = asyncio.get_running_loop()
    get_conversation = store.get_conversation

    def delayed_get(conversation_id: str) -> Conversation | None:
        conv = get_conversation(conversation_id)
        if conversation_id == child.id and not release_read.is_set():
            # Hold the real DB snapshot while a newer lifecycle edge arrives.
            loop.call_soon_threadsafe(read_started.set)
            assert release_read.wait(_TASK_TIMEOUT_S)
            if lookup_result == "error":
                raise RuntimeError("status lookup unavailable")
            if lookup_result == "missing":
                return None
        return conv

    monkeypatch.setattr(store, "get_conversation", delayed_get)
    gate = asyncio.Event()
    gate.set()
    # Only the runner transport is scripted; the relay and persistence are real.
    runner = _ScriptedThenDropRunnerClient([], gate)
    origin = "runner_disconnected_mid_turn" if failure_path == "relay" else "runner_offline_sweep"
    task = None
    try:
        with capture_debug_rows("server") as rows:
            task = asyncio.create_task(
                sessions_module._relay_runner_stream(
                    child.id,
                    runner,  # type: ignore[arg-type]
                    store,
                )
                if failure_path == "relay"
                else sessions_module._mark_runner_sessions_offline(
                    [snapshot],
                    ErrorDetail(code="runner_disconnected", message="Disconnected"),
                    store,
                )
            )
            await asyncio.wait_for(read_started.wait(), timeout=_TASK_TIMEOUT_S)
            sessions_module._publish_status(child.id, arriving_status)
            release_read.set()
            await asyncio.wait_for(task, timeout=_TASK_TIMEOUT_S)

        expected = "failed" if expect_failed else arriving_status
        assert sessions_module._session_status_cache[child.id] == expected
        refreshed = get_conversation(child.id)
        assert refreshed is not None
        error = sessions_module._last_task_error_from_labels(refreshed.labels)
        if expect_failed:
            assert error is not None and error["code"] == "runner_disconnected"
            items = store.list_items(parent.id).data
            assert len(items) == 1
            assert items[0].data.resource["status"] == "failed"
        else:
            assert error is None
            assert store.list_items(parent.id).data == []
            assert not any(row["event_name"] == "session_turn_failed" for row in rows)

        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert decision["level"] == "WARNING"
        assert (
            decision["attributes"].items()
            >= {
                "origin": origin,
                "decision": "failed_mid_turn" if expect_failed else "idle_no_failure",
                "status_source": "cache",
                "cached_session_status": arriving_status,
                "status_lookup": lookup_result,
            }.items()
        )
        if lookup_result == "found":
            assert decision["attributes"]["persisted_session_status"] == persisted_status
            assert decision["attributes"]["parent_session_id"] == parent.id
            assert decision["attributes"]["session_kind"] == "sub_agent"
    finally:
        release_read.set()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        sessions_module._session_status_cache.pop(child.id, None)
        session_stream.close(child.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_row", [False, True])
async def test_relay_preserves_existing_error_when_live_status_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
    missing_row: bool,
) -> None:
    """
    An unreadable or missing row cannot establish an interrupted turn.

    The relay exits cleanly without publishing a fabricated failure, clearing
    a genuine earlier error, or inventing an idle status.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _ScriptedThenDropRunnerClient([], gate)
    store = _RecordingLabelStore()

    def unavailable_conversation(conversation_id: str) -> None:
        if not missing_row:
            raise RuntimeError("db blip")

    monkeypatch.setattr(store, "get_conversation", unavailable_conversation)
    session_id = "abcdef0123456789abcdef0123456789"
    original_labels = {"omnigent.last_task_error_code": "required_terminal_exited"}
    store.labels[session_id] = dict(original_labels)

    try:
        assert sessions_module._session_status_cache.get(session_id) is None

        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_unreadable_row",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None

        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        # The relay survives the read failure without changing session state.
        assert handle.task.exception() is None
        assert session_id not in sessions_module._session_status_cache
        assert store.labels[session_id] == original_labels
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


class _FlakyThenHealthyRunnerClient:
    """Fake runner client that drops once, then serves a clean stream.

    The first ``stream`` call raises the ``ConnectionError`` shape
    ``WSTunnelTransport`` emits while the runner is deregistered; later
    calls serve a heartbeat and a terminating ``[DONE]``.
    """

    def __init__(self) -> None:
        self.calls = 0

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _HeartbeatStreamResponse:
        del method, path, timeout
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("tunnel closed before request completed")
        release = asyncio.Event()
        release.set()
        return _HeartbeatStreamResponse(release)


class _RepeatedRecoveryRunnerClient:
    """Drop before readiness, recover, drop after readiness, then recover again."""

    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()
        self.release.set()

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _HeartbeatStreamResponse:
        del method, path, timeout
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("tunnel closed before request completed")
        return _HeartbeatStreamResponse(self.release, drop=self.calls == 2)


class _NeverReadyStreamResponse:
    """SSE response that never yields the readiness heartbeat."""

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release

    async def __aenter__(self) -> _NeverReadyStreamResponse:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        await self._release.wait()
        if False:
            yield ""


class _DropThenNeverReadyRunnerClient:
    """Drop once, then wait before readiness until the relay is cancelled."""

    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _NeverReadyStreamResponse:
        del method, path, timeout
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("tunnel closed before request completed")
        self.started.set()
        return _NeverReadyStreamResponse(self.release)


class _DelayedNeverReadyStreamResponse:
    """SSE response that spends longer than grace before dropping."""

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s

    async def __aenter__(self) -> _DelayedNeverReadyStreamResponse:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback

    def raise_for_status(self) -> None:
        """The scripted stream represents a successful HTTP response."""

    async def aiter_text(self) -> AsyncIterator[str]:
        await asyncio.sleep(self._delay_s)
        raise ConnectionError("tunnel closed before request completed")
        if False:
            yield ""


class _LongNoReadyAttemptRunnerClient:
    """A no-ready attempt exceeds grace before a later ready recovery."""

    def __init__(self, delay_s: float) -> None:
        self.calls = 0
        self._delay_s = delay_s

    def stream(
        self,
        method: str,
        path: str,
        *,
        timeout: Any,
    ) -> _HeartbeatStreamResponse | _DelayedNeverReadyStreamResponse:
        del method, path, timeout
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("tunnel closed before request completed")
        if self.calls == 2:
            return _DelayedNeverReadyStreamResponse(self._delay_s)
        release = asyncio.Event()
        release.set()
        return _HeartbeatStreamResponse(release)


@pytest.mark.asyncio
async def test_relay_retries_transport_drop_within_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A transport drop inside the grace reconnects without failing the session.

    Transient tunnel drops (ingress recycles, sleep-wake reconnects)
    re-register the runner well inside the grace, so the relay must retry
    its stream instead of publishing ``failed``/``runner_disconnected``
    for a blip the next attempt rides out.
    """
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._RELAY_RETRY_INTERVAL_S",
        0.01,
    )
    sessions_module._runner_relay_tasks.clear()
    fake_runner = _FlakyThenHealthyRunnerClient()
    store = _RecordingLabelStore()
    session_id = "5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d"

    try:
        with capture_debug_rows("server") as rows:
            handle = await sessions_module._ensure_runner_relay_ready(
                session_id,
                "runner_flaky_then_healthy",
                fake_runner,  # type: ignore[arg-type]
                conversation_store=store,  # type: ignore[arg-type]
            )
            assert handle is not None
            await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert fake_runner.calls == 2, "relay did not retry after the drop"
        # The blip resolved silently: no failed status reached the cache
        # and no runner_disconnected labels were persisted.
        assert sessions_module._session_status_cache.get(session_id) is None
        assert store.labels.get(session_id) is None
        # It is still recorded: one outage-start row naming the grace the turn
        # was held for, and no give-up row since the retry rode it out.
        from omnigent.server.routes._sessions.orchestration import RUNNER_DISCONNECT_GRACE_S

        events = [row["event_name"] for row in rows]
        assert events.count("runner_stream_transport_lost") == 1
        assert events.count("runner_stream_recovered") == 1
        assert "runner_stream_disconnected" not in events
        lost = next(row for row in rows if row["event_name"] == "runner_stream_transport_lost")
        recovered = next(row for row in rows if row["event_name"] == "runner_stream_recovered")
        assert lost["session_id"] == session_id
        assert lost["turn_id"] is None
        assert lost["attributes"]["runner_id"] == "runner_flaky_then_healthy"
        assert lost["attributes"]["stream_ready"] == "False"
        assert lost["attributes"]["grace_s"] == str(RUNNER_DISCONNECT_GRACE_S)
        assert lost["attributes"]["telemetry_schema"] == "runner_stream_recovery.v1"
        assert recovered["session_id"] == session_id
        assert recovered["turn_id"] is None
        assert recovered["attributes"]["outage_id"] == lost["attributes"]["outage_id"]
        assert recovered["attributes"]["runner_id"] == "runner_flaky_then_healthy"
        assert recovered["attributes"]["recovery_attempt"] == "1"
        assert recovered["attributes"]["recovery_evidence"] == "stream_heartbeat"
        assert recovered["attributes"]["telemetry_schema"] == "runner_stream_recovery.v1"
        assert float(recovered["attributes"]["outage_s"]) >= 0
    finally:
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_relay_recovery_rows_get_fresh_ids_for_repeated_ready_drop_cycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each ready-confirmed outage gets one distinct, serializer-visible ID."""
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._RELAY_RETRY_INTERVAL_S", 0.0
    )
    sessions_module._runner_relay_tasks.clear()
    runner = _RepeatedRecoveryRunnerClient()
    store = _RecordingLabelStore()
    session_id = "6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e"
    sessions_module._session_active_response_cache[session_id] = "turn-loss"

    try:
        with capture_debug_rows("server") as rows:
            await asyncio.wait_for(
                sessions_module._relay_runner_stream(
                    session_id,
                    runner,  # type: ignore[arg-type]
                    store,  # type: ignore[arg-type]
                    runner_id="runner_repeated_recovery",
                ),
                timeout=_TASK_TIMEOUT_S,
            )

        losses = [row for row in rows if row["event_name"] == "runner_stream_transport_lost"]
        recoveries = [row for row in rows if row["event_name"] == "runner_stream_recovered"]
        assert runner.calls == 3
        assert len(losses) == len(recoveries) == 2
        loss_ids = {row["attributes"]["outage_id"] for row in losses}
        recovery_ids = {row["attributes"]["outage_id"] for row in recoveries}
        assert len(loss_ids) == 2
        assert recovery_ids == loss_ids
        assert {row["attributes"]["stream_ready"] for row in losses} == {"False", "True"}
        assert {row["turn_id"] for row in losses} == {"turn-loss"}
        assert {row["turn_id"] for row in recoveries} == {"turn-loss"}
        assert all(
            row["attributes"]["telemetry_schema"] == "runner_stream_recovery.v1"
            for row in losses + recoveries
        )
        assert all(float(row["attributes"]["outage_s"]) >= 0 for row in recoveries)
        assert not any(row["event_name"] == "runner_stream_disconnected" for row in rows)
    finally:
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_active_response_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_relay_cancellation_before_ready_emits_no_recovery_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled/rebound retry before heartbeat leaves its outage censored."""
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._RELAY_RETRY_INTERVAL_S", 0.0
    )
    sessions_module._runner_relay_tasks.clear()
    runner = _DropThenNeverReadyRunnerClient()
    session_id = "7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f"
    task: asyncio.Task[None] | None = None

    try:
        with capture_debug_rows("server") as rows:
            task = asyncio.create_task(
                sessions_module._relay_runner_stream(
                    session_id,
                    runner,  # type: ignore[arg-type]
                    _RecordingLabelStore(),
                    runner_id="runner_cancel_before_ready",
                )
            )
            await asyncio.wait_for(runner.started.wait(), timeout=_TASK_TIMEOUT_S)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert any(row["event_name"] == "runner_stream_transport_lost" for row in rows)
        assert not any(row["event_name"] == "runner_stream_recovered" for row in rows)
    finally:
        runner.release.set()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        sessions_module._runner_relay_tasks.clear()


@pytest.mark.asyncio
async def test_relay_giveup_matches_loss_outage_and_turn_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A give-up row reuses the exact loss ID and loss-time turn identity."""
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.0
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    gate.set()
    runner = _TunnelCloseRunnerClient(gate)
    store = _RecordingLabelStore()
    session_id = "8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f30"
    sessions_module._session_active_response_cache[session_id] = "turn-giveup"

    try:
        with capture_debug_rows("server") as rows:
            await asyncio.wait_for(
                sessions_module._relay_runner_stream(
                    session_id,
                    runner,  # type: ignore[arg-type]
                    store,  # type: ignore[arg-type]
                    runner_id="runner_giveup_identity",
                ),
                timeout=_TASK_TIMEOUT_S,
            )

        lost = next(row for row in rows if row["event_name"] == "runner_stream_transport_lost")
        giveup = next(row for row in rows if row["event_name"] == "runner_stream_disconnected")
        assert lost["turn_id"] == "turn-giveup"
        assert giveup["turn_id"] == "turn-giveup"
        assert giveup["attributes"]["outage_id"] == lost["attributes"]["outage_id"]
        assert giveup["attributes"]["runner_id"] == "runner_giveup_identity"
        assert giveup["attributes"]["telemetry_schema"] == "runner_stream_recovery.v1"
        assert not any(row["event_name"] == "runner_stream_recovered" for row in rows)
    finally:
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_active_response_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_relay_long_unready_attempt_starts_a_new_outage_without_false_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grace reset without heartbeat does not recover the prior outage."""
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S", 0.01
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._RELAY_RETRY_INTERVAL_S", 0.0
    )
    sessions_module._runner_relay_tasks.clear()
    runner = _LongNoReadyAttemptRunnerClient(delay_s=0.05)
    session_id = "9e0f1a2b3c4d5e6f7a8b9c0d1e2f3041"

    try:
        with capture_debug_rows("server") as rows:
            await asyncio.wait_for(
                sessions_module._relay_runner_stream(
                    session_id,
                    runner,  # type: ignore[arg-type]
                    _RecordingLabelStore(),
                    runner_id="runner_long_unready",
                ),
                timeout=_TASK_TIMEOUT_S,
            )

        losses = [row for row in rows if row["event_name"] == "runner_stream_transport_lost"]
        recoveries = [row for row in rows if row["event_name"] == "runner_stream_recovered"]
        assert runner.calls == 3
        assert len(losses) == 2
        assert len(recoveries) == 1
        assert all(row["attributes"]["stream_ready"] == "False" for row in losses)
        assert recoveries[0]["attributes"]["outage_id"] == losses[1]["attributes"]["outage_id"]
        assert recoveries[0]["attributes"]["outage_id"] != losses[0]["attributes"]["outage_id"]
    finally:
        sessions_module._runner_relay_tasks.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "cached", "live_status", "intentional_stop", "fail_idle_top_level", "expect_failed"),
    [
        # A turn was in flight when the runner went away — fail it, with cause.
        ("default", "running", None, False, False, True),
        ("sub_agent", "running", None, False, False, True),
        ("sub_agent", "waiting", None, False, False, True),
        # A sub-agent that finished its work keeps that outcome: the runner
        # leaving does not retroactively fail completed work (this is the
        # whole Agents-rail-goes-red bug).
        ("sub_agent", "idle", None, False, False, False),
        ("default", "idle", None, False, False, False),
        # Cache miss falls back to the persisted row value.
        ("default", None, "running", False, False, True),
        ("sub_agent", None, "running", False, False, True),
        ("sub_agent", None, "waiting", False, False, True),
        ("sub_agent", None, "idle", False, False, False),
        ("default", None, "idle", False, False, False),
        ("default", None, None, False, False, False),
        # Local turn edges can be ahead of asynchronous persistence.
        ("sub_agent", "idle", "running", False, False, False),
        ("sub_agent", "running", "idle", False, False, True),
        # Stop / archive drop the tunnel on purpose; the relay owns that path.
        ("default", "running", None, True, False, False),
        # A crash report also covers the runner that died before it could run
        # anything, so an idle TOP-LEVEL session is failed — but an idle
        # sub-agent (spawned by an already-live runner) still is not.
        ("default", "idle", None, False, True, True),
        ("sub_agent", "idle", None, False, True, False),
        # A crash report never downgrades an interrupted turn: a mid-turn
        # sub-agent is failed under either flag.
        ("sub_agent", "waiting", None, False, True, True),
        # An intentional teardown still wins over the crash-report flag.
        ("default", "idle", None, True, True, False),
    ],
)
async def test_mark_runner_sessions_offline_only_fails_interrupted_turns(
    db_uri: str,
    kind: str,
    cached: str | None,
    live_status: str | None,
    intentional_stop: bool,
    fail_idle_top_level: bool,
    expect_failed: bool,
) -> None:
    """
    Only the sessions a departed runner interrupted are failed, with cause.

    Sub-agents ride their parent's runner, so a drop reaches every child
    bound to it. Marking them all ``failed`` painted the whole Agents rail
    red for sub-agents that had completed successfully, and — because the
    fan-out carried no ``ErrorDetail`` — left a failure the UI could not
    tell from a real one and the reconnect recovery could not clear.
    """
    from omnigent.runtime import session_stream
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    parent_id = store.create_conversation().id if kind == "sub_agent" else None
    conv = store.create_conversation(
        kind=kind, parent_conversation_id=parent_id, runner_id="runner-offline"
    )
    session_id = conv.id
    if live_status is not None:
        store.set_session_live_status(session_id, live_status)
    snapshot = store.get_conversation(session_id)
    assert snapshot is not None
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    if cached is not None:
        sessions_module._session_status_cache[session_id] = cached
    if intentional_stop:
        sessions_module._intentional_stop_sessions[session_id] = "runner-offline"
    store.set_background_work_running(session_id, True, runner_id="runner-offline")
    session_live_state.configure(store)

    try:
        await sessions_module._mark_runner_sessions_offline(
            [snapshot],
            error,
            store,
            fail_idle_top_level=fail_idle_top_level,
        )
        session_live_state.submit("drain", lambda: None).result(timeout=10)

        # The departed runner's stored flag is cleared, whatever the turn did.
        swept = store.get_conversation(session_id)
        assert swept is not None and swept.background_work_running is False
        status = sessions_module._session_status_cache.get(session_id)
        refreshed = store.get_conversation(session_id)
        assert refreshed is not None
        persisted = sessions_module._last_task_error_from_labels(refreshed.labels)
        if expect_failed:
            assert status == "failed"
            # The cause must be durable: it is what lets the UI render a
            # benign "Disconnected" and what
            # ``_publish_runner_recovered_status`` matches on to clear the
            # failure when the runner comes back.
            assert persisted == {
                "code": "runner_disconnected",
                "message": "Runner disconnected unexpectedly.",
            }
        elif intentional_stop and (cached or live_status) in {"running", "waiting"}:
            assert status == "idle"
            assert persisted is None
            assert session_id not in sessions_module._intentional_stop_sessions
        else:
            assert status == cached
            assert persisted is None
    finally:
        session_live_state.configure(None)
        sessions_module._intentional_stop_sessions.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", ["runner_process_crash", "runner_disconnected"])
@pytest.mark.parametrize("parked", [False, True], ids=["repark-gap", "held-poll"])
@pytest.mark.parametrize("replacement", [False, True], ids=["no-replacement", "new-prompt"])
async def test_runner_crash_expires_only_claude_mcp_prompts(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, error_code: str, parked: bool, replacement: bool
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.runtime import pending_elicitations, session_stream
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-offline")
    store.set_session_live_status(conv.id, "waiting")
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    session_live_state.configure(store)
    claude_id = "elicit_claude_" + "a" * 32
    replacement_id = "elicit_claude_" + "b" * 32
    other_id = "elicit_other"
    future = asyncio.get_running_loop().create_future()
    if parked:
        sessions_module._harness_elicitation_registry[claude_id] = future
        sessions_module._harness_elicitation_owners[claude_id] = conv.id
    for elicitation_id, policy in (
        (claude_id, "claude_native_mcp_elicitation"),
        (other_id, "another_harness"),
    ):
        session_stream.publish(
            conv.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": elicitation_id,
                "params": {"mode": "form", "message": "Choose", "policy_name": policy},
            },
        )
    resolve = orchestration._resolve_elicitation
    publish_resolved = orchestration._publish_elicitation_resolved

    def publish_after_replacement(*args, **kwargs):
        publish_resolved(*args, **kwargs)
        if replacement:
            session_stream.publish(
                conv.id,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": replacement_id,
                    "params": {
                        "mode": "form",
                        "message": "New prompt",
                        "policy_name": "claude_native_mcp_elicitation",
                    },
                },
            )

    monkeypatch.setattr(orchestration, "_publish_elicitation_resolved", publish_after_replacement)
    try:
        await sessions_module._mark_runner_sessions_offline(
            [snapshot], ErrorDetail(code=error_code, message="Runner stopped."), store
        )
        remaining = {e["elicitation_id"] for e in pending_elicitations.snapshot_for(conv.id)}
        if error_code == "runner_process_crash":
            assert remaining == ({other_id, replacement_id} if replacement else {other_id})
            if parked:
                assert future.result().action == "cancel"
            with pytest.raises(OmnigentError) as exc:
                await resolve(
                    conv.id, {"elicitation_id": claude_id, "action": "accept"}, None, store
                )
            assert exc.value.code == ErrorCode.CONFLICT
            tombstone = sessions_module._harness_pre_resolved_elicitations[claude_id]
            assert tombstone.result.action == "cancel"
            assert tombstone.expired_on_runner_crash
            fingerprint = sessions_module._harness_elicitation_request_fingerprint(
                sessions_module.ElicitationRequestParams(
                    mode="form", message="Choose", policy_name="claude_native_mcp_elicitation"
                )
            )
            assert (
                sessions_module._consume_pre_resolved_harness_elicitation(
                    conv.id, claude_id, fingerprint
                )
                is tombstone
            )
        else:
            assert remaining == {claude_id, other_id}
            assert not future.done()
    finally:
        session_live_state.configure(None)
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)
        pending_elicitations.resolve(conv.id, claude_id)
        pending_elicitations.resolve(conv.id, other_id)
        pending_elicitations.resolve(conv.id, replacement_id)
        sessions_module._harness_elicitation_registry.pop(claude_id, None)
        sessions_module._harness_elicitation_owners.pop(claude_id, None)
        sessions_module._harness_pre_resolved_elicitations.pop(claude_id, None)


@pytest.mark.asyncio
async def test_runner_crash_fences_all_forms_before_ancestor_fanout(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.runtime import pending_elicitations, session_stream
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-offline")
    store.set_session_live_status(conv.id, "waiting")
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    session_live_state.configure(store)
    ids = ["elicit_claude_" + char * 32 for char in ("a", "b")]
    for elicitation_id in ids:
        session_stream.publish(
            conv.id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": elicitation_id,
                "params": {
                    "mode": "form",
                    "message": "Choose",
                    "policy_name": "claude_native_mcp_elicitation",
                },
            },
        )
    fanout_started = threading.Event()
    release_fanout = threading.Event()

    def block_fanout(*args):
        fanout_started.set()
        release_fanout.wait(timeout=10)

    monkeypatch.setattr(orchestration, "_publish_elicitation_resolved_to_ancestors", block_fanout)
    sweep = asyncio.create_task(
        sessions_module._mark_runner_sessions_offline(
            [snapshot], ErrorDetail(code="runner_process_crash", message="Runner stopped."), store
        )
    )
    try:
        assert await asyncio.to_thread(fanout_started.wait, 5)
        assert not pending_elicitations.snapshot_for(conv.id)
        with pytest.raises(OmnigentError) as exc:
            await orchestration._resolve_elicitation(
                conv.id, {"elicitation_id": ids[1], "action": "accept"}, None, store
            )
        assert exc.value.code == ErrorCode.CONFLICT
        assert sessions_module._harness_pre_resolved_elicitations[ids[1]].result.action == "cancel"
    finally:
        release_fanout.set()
        await sweep
        session_live_state.configure(None)
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)
        for elicitation_id in ids:
            pending_elicitations.resolve(conv.id, elicitation_id)
            sessions_module._harness_pre_resolved_elicitations.pop(elicitation_id, None)


def test_runner_crash_preserves_an_already_recorded_verdict() -> None:
    from omnigent.runtime import pending_elicitations, session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.schemas import ElicitationResult

    session_id = "conv_existing_verdict"
    elicitation_id = "elicit_claude_" + "a" * 32
    session_stream.publish(
        session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": {
                "mode": "form",
                "message": "Choose",
                "policy_name": "claude_native_mcp_elicitation",
            },
        },
    )
    previous = sessions_module._PreResolvedHarnessElicitation(
        session_id=session_id, created_at=time.time(), result=ElicitationResult(action="accept")
    )
    sessions_module._harness_pre_resolved_elicitations[elicitation_id] = previous
    try:
        assert orchestration._cancel_crashed_claude_mcp_elicitations(session_id) == []
        assert sessions_module._harness_pre_resolved_elicitations[elicitation_id] is previous
    finally:
        pending_elicitations.resolve(session_id, elicitation_id)
        sessions_module._harness_pre_resolved_elicitations.pop(elicitation_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True], ids=["persisted", "cached"])
@pytest.mark.parametrize("fail_idle_top_level", [False, True])
async def test_offline_sweep_preserves_existing_failure(
    db_uri: str, cached: bool, fail_idle_top_level: bool
) -> None:
    """A failed session keeps its saved cause when its runner is later reported gone."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-exit-after-failure")
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    store.set_labels(
        conv.id,
        {
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
        },
    )
    store.set_session_live_status(conv.id, "failed")
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    if cached:
        sessions_module._session_status_cache[conv.id] = "failed"
    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [snapshot],
                ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit"),
                store,
                fail_idle_top_level=fail_idle_top_level,
            )
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert refreshed.live_status == "failed"
        assert sessions_module._last_task_error_from_labels(refreshed.labels) == original
        assert not any(row["event_name"] == "session_turn_failed" for row in rows)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert decision["attributes"]["decision"] == (
            "already_failed" if fail_idle_top_level else "idle_no_failure"
        )
    finally:
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_idle_top_level", [False, True])
async def test_offline_sweep_records_startup_failure_for_failed_session_without_cause(
    db_uri: str, fail_idle_top_level: bool
) -> None:
    """A failed session with no saved cause still records a never-connected runner's exit.

    A host launch refusal fails a session without error labels. When its retried
    runner dies before connecting, the exit report is the only durable cause.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-exit-after-causeless-failure")
    store.set_session_live_status(conv.id, "failed")
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    exit_error = ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit")
    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [snapshot], exit_error, store, fail_idle_top_level=fail_idle_top_level
            )
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert refreshed.live_status == "failed"
        persisted = sessions_module._last_task_error_from_labels(refreshed.labels)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        failed_rows = [row for row in rows if row["event_name"] == "session_turn_failed"]
        if fail_idle_top_level:
            assert decision["attributes"]["decision"] == "failed_before_start"
            assert persisted == {"code": exit_error.code, "message": exit_error.message}
            assert len(failed_rows) == 1
        else:
            assert decision["attributes"]["decision"] == "idle_no_failure"
            assert persisted is None
            assert failed_rows == []
    finally:
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_offline_sweep_rereads_cause_when_cache_outruns_labels(db_uri: str) -> None:
    """A cached "failed" edge does not overwrite a cause the sweep snapshot predates.

    The live-status cache can read "failed" before the failure labels persist, so a
    sweep snapshot captured in that window carries no cause. Taking it at face value
    would record a startup failure and clobber the real cause; a fresh row re-read
    keeps it.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-cache-outruns-labels")
    store.set_session_live_status(conv.id, "failed")
    # The snapshot is read before the cause labels land: failed, but cause-less.
    stale = store.get_conversation(conv.id)
    assert stale is not None
    assert sessions_module._last_task_error_from_labels(stale.labels) is None
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    store.set_labels(
        conv.id,
        {
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
        },
    )
    sessions_module._session_status_cache[conv.id] = "failed"
    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [stale],
                ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit"),
                store,
                fail_idle_top_level=True,
            )
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert sessions_module._last_task_error_from_labels(refreshed.labels) == original
        assert not any(row["event_name"] == "session_turn_failed" for row in rows)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert decision["attributes"]["decision"] == "already_failed"
    finally:
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_offline_sweep_rereads_cause_on_cold_cache_labels_lag(db_uri: str) -> None:
    """A cold-cache read that predates the cause labels is re-read, not clobbered.

    ``live_status`` and the cause labels are written separately, so a cold-cache
    sweep (another replica or after a restart) can read a "failed" row before its
    cause labels land. The confirmation re-read runs on this path too, keeping the
    real cause instead of overwriting it with a startup failure.
    """
    import dataclasses

    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-cold-cache")
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    store.set_labels(
        conv.id,
        {
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
        },
    )
    store.set_session_live_status(conv.id, "failed")
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None

    class _LabelLagStore:
        """First read drops the cause labels; later reads return the real row."""

        def __init__(self, inner: SqlAlchemyConversationStore) -> None:
            self._inner = inner
            self._reads = 0

        def get_conversation(self, conversation_id: str) -> Conversation | None:
            self._reads += 1
            real = self._inner.get_conversation(conversation_id)
            if self._reads == 1 and real is not None:
                return dataclasses.replace(real, labels={})
            return real

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [snapshot],
                ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit"),
                _LabelLagStore(store),  # type: ignore[arg-type]
                fail_idle_top_level=True,
            )
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert sessions_module._last_task_error_from_labels(refreshed.labels) == original
        assert not any(row["event_name"] == "session_turn_failed" for row in rows)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert decision["attributes"]["decision"] == "already_failed"
    finally:
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_offline_sweep_preserves_cause_when_reread_is_unavailable(db_uri: str) -> None:
    """An unreadable row for a cache-failed session preserves its cause.

    The status cache can read "failed" before the cause labels persist. When
    the confirmation re-read fails, the sweep cannot prove the cause absent, so
    it preserves the existing failure instead of recording a startup failure
    over it.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-unreadable")
    store.set_session_live_status(conv.id, "failed")
    # The snapshot is read before the cause labels land: failed, but cause-less.
    stale = store.get_conversation(conv.id)
    assert stale is not None
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    store.set_labels(
        conv.id,
        {
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
        },
    )
    sessions_module._session_status_cache[conv.id] = "failed"

    class _ReadFailingStore:
        """Delegates to the real store but fails every ``get_conversation``."""

        def __init__(self, inner: SqlAlchemyConversationStore) -> None:
            self._inner = inner

        def get_conversation(self, conversation_id: str) -> object:
            raise RuntimeError("simulated transient read failure")

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [stale],
                ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit"),
                _ReadFailingStore(store),  # type: ignore[arg-type]
                fail_idle_top_level=True,
            )
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert sessions_module._last_task_error_from_labels(refreshed.labels) == original
        assert not any(row["event_name"] == "session_turn_failed" for row in rows)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert decision["attributes"]["decision"] == "already_failed"
    finally:
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_matches", [True, False], ids=["same_runner", "replacement_runner"])
async def test_offline_sweep_scopes_preserved_cause_to_owning_runner(
    db_uri: str, owner_matches: bool
) -> None:
    """A stale cause from a prior runner attempt must not hide a new runner's exit.

    A failed session's cause belongs to the runner that recorded it. When the
    session is rebound and the replacement runner dies before connecting, that
    exit has to surface instead of the previous runner's unrelated cause; only
    the owning runner's own later exit keeps the existing cause.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-owner")
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    # Record the cause scoped to the owning runner through the real path.
    await sessions_module._persist_session_status_error_labels(
        conv.id,
        ErrorDetail(code=original["code"], message=original["message"]),
        store,
        owner_runner_id="runner-owner",
    )
    store.set_session_live_status(conv.id, "failed")
    exiting_runner = "runner-owner" if owner_matches else "runner-replacement"
    if not owner_matches:
        store.replace_runner_id(conv.id, exiting_runner)
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    assert snapshot.runner_id == exiting_runner
    exit_error = ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit")
    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [snapshot], exit_error, store, fail_idle_top_level=True
            )
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert refreshed.live_status == "failed"
        persisted = sessions_module._last_task_error_from_labels(refreshed.labels)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        if owner_matches:
            assert decision["attributes"]["decision"] == "already_failed"
            assert persisted == original
        else:
            assert decision["attributes"]["decision"] == "failed_before_start"
            assert persisted == {"code": exit_error.code, "message": exit_error.message}
    finally:
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_offline_sweep_preserves_cause_when_session_rebound_mid_sweep(
    db_uri: str,
) -> None:
    """A rebind between snapshot and re-read must not clobber the owner's cause.

    The exiting runner's cause belongs to the runner the sweep snapshot captured.
    If the session is rebound to a replacement after that snapshot, the
    confirmation re-read sees the new binding; comparing the cause against it
    would mis-scope the owner and overwrite a valid failure with a startup error.
    Anchoring ownership to the exiting runner keeps the cause.
    """
    from omnigent.runtime import session_stream
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-exiting")
    store.set_session_live_status(conv.id, "failed")
    # Snapshot the exiting runner's row before its cause labels land.
    stale = store.get_conversation(conv.id)
    assert stale is not None
    assert stale.runner_id == "runner-exiting"
    original = {"code": "native_turn_error", "message": "Synthetic provider rejection"}
    store.set_labels(
        conv.id,
        {
            "omnigent.last_task_error_code": original["code"],
            "omnigent.last_task_error_message": original["message"],
            "omnigent.last_task_error_runner_id": "runner-exiting",
        },
    )
    # A concurrent reconnect rebinds the row to a replacement before the re-read.
    store.replace_runner_id(conv.id, "runner-replacement")
    # The replacement reported a background shell through another replica.
    store.set_background_work_running(conv.id, True)
    sessions_module._session_status_cache[conv.id] = "failed"
    session_live_state.configure(store)
    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [stale],
                ErrorDetail(code="runner_failed_to_start", message="Synthetic runner exit"),
                store,
                fail_idle_top_level=True,
            )
        session_live_state.submit("drain", lambda: None).result(timeout=10)
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        assert sessions_module._last_task_error_from_labels(refreshed.labels) == original
        assert not any(row["event_name"] == "session_turn_failed" for row in rows)
        decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert decision["attributes"]["decision"] == "already_failed"
        # Sweeping the exiting runner leaves the replacement's flag.
        assert refreshed.background_work_running is True
    finally:
        session_live_state.configure(None)
        sessions_module._session_status_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot_age", "current_age", "transferred"),
    [
        (60, 0, True),
        (None, 0, True),
        (0, 0, False),
        (3600, 1800, False),
        (60, None, False),
    ],
    ids=["renewed", "first-heartbeat", "unchanged", "expired-renewal", "cleared"],
)
async def test_offline_sweep_preserves_runner_renewed_on_another_replica(
    db_uri: str,
    snapshot_age: int | None,
    current_age: int | None,
    transferred: bool,
) -> None:
    """A fresh heartbeat after the sweep snapshot belongs to the adopting replica."""
    import time

    from omnigent.runtime import session_stream
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    runner_id = "runner-remote-renewal"
    conv = store.create_conversation(runner_id=runner_id)
    store.set_session_live_status(conv.id, "running")
    now = int(time.time())
    if snapshot_age is not None:
        store.touch_runner_liveness([runner_id], now=now - snapshot_age)
    snapshot = store.get_conversation(conv.id)
    assert snapshot is not None
    # Another replica's connection leaves this replica's caches unchanged.
    if current_age is None:
        store.clear_runner_liveness(runner_id)
    else:
        store.touch_runner_liveness([runner_id], now=now - current_age)
    sessions_module._session_status_cache[conv.id] = "running"
    sessions_module._session_active_response_cache[conv.id] = "response-remote-renewal"
    session_live_state.configure(store)
    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [snapshot],
                ErrorDetail(
                    code="runner_disconnected", message="Runner disconnected unexpectedly."
                ),
                store,
            )
            session_live_state.submit("drain", lambda: None).result(timeout=10)
        refreshed = store.get_conversation(conv.id)
        assert refreshed is not None
        failures = [row for row in rows if row["event_name"] == "session_turn_failed"]
        if transferred:
            assert refreshed.live_status == "running"
            assert sessions_module._last_task_error_from_labels(refreshed.labels) is None
            assert conv.id not in sessions_module._session_status_cache
            assert conv.id not in sessions_module._session_active_response_cache
            assert not failures
        else:
            assert refreshed.live_status == "failed"
            assert sessions_module._session_status_cache.get(conv.id) == "failed"
            assert sessions_module._last_task_error_from_labels(refreshed.labels) is not None
            assert len(failures) == 1
    finally:
        session_live_state.configure(None)
        sessions_module._session_status_cache.pop(conv.id, None)
        sessions_module._session_active_response_cache.pop(conv.id, None)
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_offline_sweep_keeps_the_flag_a_reconnected_runner_reported(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runner that reconnects under the same id while the sweep runs keeps its report.

    The sweep handles the first session, the runner reconnects here and resyncs a
    running shell on the second, then the sweep reaches the second session. Neither
    this replica's copy nor the stored flag may be cleared.
    """
    import time

    from omnigent.runtime import session_stream
    from omnigent.server import session_live_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    first = store.create_conversation(runner_id="runner-back")
    second = store.create_conversation(runner_id="runner-back")
    snapshots = [store.get_conversation(first.id), store.get_conversation(second.id)]
    assert all(snapshot is not None for snapshot in snapshots)
    online: set[str] = set()

    class _Router:
        def runner_is_online(self, runner_id: str) -> bool:
            return runner_id in online

    decide = orchestration._runner_disconnect_requires_failure

    async def reconnect_during_the_sweep(*args: Any, **kwargs: Any) -> bool:
        if not online:
            online.add("runner-back")
            store.touch_runner_liveness(["runner-back"], now=int(time.time()))
            sessions_module._set_background_work_running(second.id, True)
        return await decide(*args, **kwargs)

    monkeypatch.setattr(
        orchestration, "_runner_disconnect_requires_failure", reconnect_during_the_sweep
    )
    monkeypatch.setattr(orchestration, "get_server_runner_router", lambda: _Router())
    session_live_state.configure(store)
    try:
        await sessions_module._mark_runner_sessions_offline(
            snapshots,  # type: ignore[arg-type]
            ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly."),
            store,
        )
        session_live_state.submit("drain", lambda: None).result(timeout=10)
        refreshed = store.get_conversation(second.id)
        assert refreshed is not None
        assert refreshed.background_work_running is True
    finally:
        session_live_state.configure(None)
        for conv in (first, second):
            sessions_module._session_status_cache.pop(conv.id, None)
            session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_persist_error_labels_records_passed_owner_runner_despite_rebind(
    db_uri: str,
) -> None:
    """The persisted owner is the caller's runner, not the row's current binding.

    A rebind can move the row's binding before the labels land, so re-reading it
    would mis-scope the cause. Passing the source runner keeps the attribution
    correct while the public projection stays free of the owning runner.
    """
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(runner_id="runner-rebound")
    await sessions_module._persist_session_status_error_labels(
        conv.id,
        ErrorDetail(code="native_turn_error", message="Synthetic provider rejection"),
        store,
        owner_runner_id="runner-source",
    )
    refreshed = store.get_conversation(conv.id)
    assert refreshed is not None
    assert refreshed.labels.get("omnigent.last_task_error_runner_id") == "runner-source"
    assert sessions_module._last_task_error_from_labels(refreshed.labels) == {
        "code": "native_turn_error",
        "message": "Synthetic provider rejection",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("background_task_count", [2, None], ids=["background-shells", "unknown"])
@pytest.mark.parametrize(
    ("labels", "fail_idle_top_level", "decision"),
    [
        ({"omnigent.wrapper": "claude-code-native-ui-subagent"}, False, "subagent_unobserved"),
        ({"omnigent.wrapper": "claude-code-native-ui-subagent"}, True, "subagent_unobserved"),
        ({"omnigent.wrapper": "codex-native-ui-subagent"}, False, "subagent_unobserved"),
        ({"omnigent.acp.subagent_id": "acp_sub_1"}, False, "subagent_unobserved"),
        # A sys_session_create child's failure label drives the runner's
        # restart recovery, so its saved status still decides.
        ({}, False, "failed_mid_turn"),
    ],
)
async def test_offline_sweep_saved_subagent_turn_without_a_cached_edge(
    db_uri: str,
    background_task_count: int | None,
    labels: dict[str, str],
    fail_idle_top_level: bool,
    decision: str,
) -> None:
    """
    A saved running status alone does not fail a native parent's sub-agent mirror.

    A mirror can still read ``running`` after its last idle edge, so failing
    on it painted finished children red. The parent's runtime owns the turn
    and its result; reconnect re-attaches the mirror, which still counts as
    interrupted.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.child_session_recovery import _interrupted
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    if labels:
        store.set_labels(child.id, labels)
    store.set_session_live_status(child.id, "running")
    snapshot = store.get_conversation(child.id)
    assert snapshot is not None
    error = ErrorDetail(code="runner_disconnected", message="Runner disconnected unexpectedly.")
    if background_task_count is not None:
        sessions_module._session_background_task_count_cache[child.id] = background_task_count

    try:
        with capture_debug_rows("server") as rows:
            await sessions_module._mark_runner_sessions_offline(
                [snapshot], error, store, fail_idle_top_level=fail_idle_top_level
            )

        refreshed = store.get_conversation(child.id)
        assert refreshed is not None
        persisted = sessions_module._last_task_error_from_labels(refreshed.labels)
        if decision == "subagent_unobserved":
            assert refreshed.live_status == "running"
            assert persisted is None
            assert store.list_items(parent.id).data == []
            assert _interrupted(refreshed)
        else:
            assert persisted is not None and persisted["code"] == "runner_disconnected"
            assert child.id not in sessions_module._session_background_task_count_cache
        logged = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
        assert logged["attributes"]["origin"] == "runner_offline_sweep"
        assert logged["attributes"]["decision"] == decision
        assert logged["attributes"]["status_source"] == "persisted"
        assert logged["attributes"]["session_kind"] == "sub_agent"
        if background_task_count is not None:
            assert logged["attributes"]["cached_background_task_count"] == str(
                background_task_count
            )
        else:
            assert "cached_background_task_count" not in logged["attributes"]
    finally:
        sessions_module._session_background_task_count_cache.pop(child.id, None)
        sessions_module._session_status_cache.pop(child.id, None)
        session_stream.close(child.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mark_older_than_grace",
    [
        pytest.param(False, id="fresh-mark"),
        pytest.param(True, id="mark-older-than-grace"),
    ],
)
async def test_relay_does_not_fail_turn_during_server_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    mark_older_than_grace: bool,
) -> None:
    """
    A stream drop while THIS server is shutting down leaves the turn alone.

    Shutdown closes the runner tunnels, which drops every relay stream; the
    runner itself is alive and reconnects to the replacement server. The
    give-up path must publish no ``failed`` status and persist no
    ``runner_disconnected`` labels for that self-inflicted loss, even when it
    only decides a full disconnect grace after the shutdown mark was set.
    """
    import time

    from omnigent.runtime import session_stream
    from omnigent.server import shutdown_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    # The production grace, read before it is patched to 0 for the test.
    production_grace_s = orchestration.RUNNER_DISCONNECT_GRACE_S
    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.0)
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _TunnelCloseRunnerClient(gate)
    store = _RecordingLabelStore(live_status="running")
    session_id = "5b1e2d7c9a4f4e0b8c3d2a1f6e7d8c9b"
    sessions_module._session_status_cache[session_id] = "running"
    if mark_older_than_grace:
        # The tunnels closed a full production grace, plus slack, ago.
        monkeypatch.setattr(
            shutdown_state, "_marked_at", time.monotonic() - (production_grace_s + 5.0)
        )
    else:
        shutdown_state.mark_server_shutting_down()

    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_server_shutdown",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert session_id not in store.labels, "shutdown-time drop persisted failure labels"
        assert sessions_module._session_status_cache.get(session_id) == "running"
    finally:
        shutdown_state.reset_for_tests()
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_relinquishes_a_turn_this_replica_handed_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A drop after this replica handed the runner's tunnel off leaves the turn to its new replica.

    The handoff mark alone decides, even with every store read failing and a
    stale cached ``running`` status; the relay drops its local state instead
    of publishing a failure.
    """
    from omnigent.runtime import session_stream
    from omnigent.server import shutdown_state
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(orchestration, "RUNNER_DISCONNECT_GRACE_S", 0.0)
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    runner_id = "runner_handed_off_here"
    session_id = "fedcba9876543210fedcba9876543210"
    store = _RecordingLabelStore(live_status="running")

    def unavailable(conversation_id: str) -> Any:
        raise ConnectionError("live-state backend unavailable")

    monkeypatch.setattr(store, "get_runner_liveness", unavailable)
    monkeypatch.setattr(store, "get_conversation", unavailable)
    handle = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            runner_id,
            _TunnelCloseRunnerClient(gate),  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        sessions_module._session_status_cache[session_id] = "running"
        sessions_module._session_blocked_on_cache[session_id] = "permission prompt"
        shutdown_state.mark_runner_handed_off(runner_id, reason="rebalance")

        with capture_debug_rows("server") as rows:
            gate.set()
            await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert handle.task.exception() is None
        assert session_id not in store.labels
        assert session_id not in sessions_module._session_status_cache
        assert sessions_module._blocked_on_for(session_id, None) is None
        assert not any(row["event_name"] == "session_turn_failed" for row in rows)
        outcome = next(row for row in rows if row["event_name"] == "runner_stream_disconnected")
        attributes = cast("dict[str, object]", outcome["attributes"])
        assert attributes["decision"] == "handed_off"
        assert attributes["runner_handoff_reason"] == "rebalance"
    finally:
        shutdown_state.reset_for_tests()
        gate.set()
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_blocked_on_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_reads_handoff_evidence_with_conversation_database_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A conversation-engine outage must not hide a healthy metadata heartbeat."""
    import time

    from sqlalchemy import event

    from omnigent.server.routes._sessions.orchestration import _relay_runner_live_elsewhere

    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}",
    )
    runner_id = "runner_handed_off"
    conversation = store.create_conversation(runner_id=runner_id)
    now = int(time.time())
    store.touch_runner_liveness([runner_id], now)
    monkeypatch.setattr(
        "omnigent.server.session_live_state.last_liveness_stamp",
        lambda _runner_id: now - 1,
    )

    def unavailable(*_args: Any) -> None:
        raise ConnectionError("conversation database unavailable")

    event.listen(store._conv_engine, "before_cursor_execute", unavailable)
    try:
        with pytest.raises(ConnectionError, match="conversation database unavailable"):
            store.get_session_connectivity([conversation.id])
        assert await asyncio.wait_for(
            _relay_runner_live_elsewhere(conversation.id, store), timeout=_TASK_TIMEOUT_S
        )
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", unavailable)


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_backend_unavailable", [False, True])
async def test_relay_stays_quiet_when_runner_is_live_on_another_replica(
    monkeypatch: pytest.MonkeyPatch,
    conversation_backend_unavailable: bool,
) -> None:
    """
    A runner already re-tunnelled to another replica is not failed here.

    The runner may reconnect elsewhere before this replica's grace expires
    (ingress recycle, a 4003 close after a silent stretch). That replica's
    fresh ``runner_last_seen`` stamp means it now owns the turn, so this
    drop must publish no ``failed`` status and persist no
    ``runner_disconnected`` labels — mirroring the idle-session case.
    """
    import time

    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _TunnelCloseRunnerClient(gate)
    runner_id = "runner_live_elsewhere"
    session_id = "d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6"
    now = int(time.time())
    # This replica's own last stamp is a minute old; the row's fresh stamp can
    # only come from the replica the runner re-tunnelled to.
    monkeypatch.setattr(
        "omnigent.server.session_live_state.last_liveness_stamp",
        lambda _runner_id: now - 60,
    )
    store = _RecordingLabelStore(runner_liveness={session_id: (runner_id, now)})
    if conversation_backend_unavailable:

        def unavailable(conversation_id: str) -> Any:
            raise ConnectionError("conversation backend unavailable")

        monkeypatch.setattr(store, "get_conversation", unavailable)
    # A turn is in flight, so a plain disconnect (without the cross-replica
    # check) would otherwise fail it.
    sessions_module._session_status_cache[session_id] = "running"
    sessions_module._session_active_response_cache[session_id] = "response-live-elsewhere"

    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            runner_id,
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert session_id not in store.labels, "drop persisted failure labels"
        assert sessions_module._session_status_cache.get(session_id) is None
        assert sessions_module._session_active_response_cache.get(session_id) is None
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_active_response_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["moved_before_loss", "moved_during_outage", "unchanged"])
async def test_relay_does_not_fail_a_session_that_moved_to_another_runner(
    monkeypatch: pytest.MonkeyPatch,
    binding: str,
) -> None:
    """
    A relay left over from the session's previous runner does not fail it.

    The session moved to a new runner served by another replica, so nothing
    here cancelled this relay. When the previous runner later exits, the
    stored binding already names the new runner: this replica must publish no
    ``failed`` status, even with a stale cached ``running``. A move during the
    outage can be the lost runner's own crash recovery, and a binding that
    never moved has no newer owner, so both still fail the interrupted turn.
    """
    import time

    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    previous_runner_id = "runner_previous"
    session_id = "4c3b2a1f0e9d48c7b6a5f4e3d2c1b0a9"
    # An hour-old stamp is not fresh evidence for either runner.
    stale_stamp = int(time.time()) - 3600
    store = _RecordingLabelStore(live_status="running")
    reads: list[str] = []

    def stored_binding(conversation_id: str) -> tuple[str, int]:
        reads.append(conversation_id)
        if binding == "moved_before_loss" or (binding == "moved_during_outage" and len(reads) > 1):
            return ("runner_current", stale_stamp)
        return (previous_runner_id, stale_stamp)

    monkeypatch.setattr(store, "get_runner_liveness", stored_binding)
    sessions_module._session_status_cache[session_id] = "running"
    sessions_module._session_active_response_cache[session_id] = "response-current"
    handle = None
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            previous_runner_id,
            _TunnelCloseRunnerClient(gate),  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        with capture_debug_rows("server") as rows:
            gate.set()
            await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert handle.task.exception() is None
        outcome = next(row for row in rows if row["event_name"] == "runner_stream_disconnected")
        attributes = cast("dict[str, object]", outcome["attributes"])
        failures = [row for row in rows if row["event_name"] == "session_turn_failed"]
        if binding == "moved_before_loss":
            assert attributes["decision"] == "rebound"
            assert not failures
            assert session_id not in store.labels, "a previous runner's exit persisted failure"
            assert sessions_module._session_status_cache.get(session_id) is None
            assert sessions_module._session_active_response_cache.get(session_id) is None
        else:
            assert attributes["decision"] == "failed_mid_turn"
            assert len(failures) == 1
            persisted = sessions_module._last_task_error_from_labels(store.labels[session_id])
            assert persisted is not None
            assert persisted["code"] == "runner_disconnected"
            assert sessions_module._session_status_cache.get(session_id) == "failed"
    finally:
        gate.set()
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        sessions_module._session_active_response_cache.pop(session_id, None)
        session_stream.close(session_id)


def test_runner_live_elsewhere_uses_preloaded_conversation_stamps() -> None:
    """The grace path can detect a newer replica from already-loaded rows."""
    import time
    from types import SimpleNamespace

    from omnigent.server.routes.sessions import (
        _runner_live_on_another_replica_from_conversations,
    )
    from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S

    now = int(time.time())
    expired_stamp = now - RUNNER_LIVENESS_TTL_S - 1
    conversations = [SimpleNamespace(runner_id="runner_a", runner_last_seen=now)]

    assert _runner_live_on_another_replica_from_conversations(conversations, "runner_a", now - 1)
    assert not _runner_live_on_another_replica_from_conversations(conversations, "runner_a", now)
    assert not _runner_live_on_another_replica_from_conversations(
        [SimpleNamespace(runner_id="runner_a", runner_last_seen=expired_stamp)],
        "runner_a",
        expired_stamp - 1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "liveness_state",
    [
        "cleared",
        "expired",
        "same-stamp",
        "older-stamp",
        "missing",
        "unavailable",
    ],
)
async def test_relay_still_fails_mid_turn_session_without_handoff_evidence(
    monkeypatch: pytest.MonkeyPatch,
    liveness_state: str,
) -> None:
    """
    Only positive evidence for this runner suppresses a mid-turn failure.

    Only a fresh stamp strictly newer than this replica's own reference
    proves another replica took over. Missing, unreadable, or mismatched
    runner metadata must still report a possible interruption.
    """
    import time

    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    fake_runner = _TunnelCloseRunnerClient(gate)
    runner_id = "runner_stale_or_cleared_stamp"
    session_id = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    now = int(time.time())
    expired_stamp = now - RUNNER_LIVENESS_TTL_S - 1
    # The expired stamp is newer than the reference, isolating the TTL check.
    reference_stamp = expired_stamp - 1 if liveness_state == "expired" else now - 1
    monkeypatch.setattr(
        "omnigent.server.session_live_state.last_liveness_stamp",
        lambda _runner_id: reference_stamp,
    )
    stamp = {
        "cleared": None,
        "expired": expired_stamp,
        "same-stamp": reference_stamp,
        "older-stamp": reference_stamp - 1,
    }.get(liveness_state, now)
    store = _RecordingLabelStore(
        runner_liveness={} if liveness_state == "missing" else {session_id: (runner_id, stamp)}
    )
    if liveness_state == "unavailable":

        def unavailable(conversation_id: str) -> Any:
            raise ConnectionError("metadata backend unavailable")

        monkeypatch.setattr(store, "get_runner_liveness", unavailable)
    sessions_module._session_status_cache[session_id] = "running"

    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            runner_id,
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert sessions_module._session_status_cache.get(session_id) == "failed"
        persisted = sessions_module._last_task_error_from_labels(store.labels[session_id])
        assert persisted is not None
        assert persisted["code"] == "runner_disconnected"
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_native_policy_notice_logs_its_persisted_cause_once(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A durable policy notice has one warning with the same session, code and cause."""
    from unittest.mock import Mock

    from omnigent.entities import ErrorData
    from omnigent.server.routes._sessions import helpers

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    published = Mock()
    monkeypatch.setattr(helpers, "_publish_error_event", published)
    reason = "Codex policy hook could not be trusted: provider name must not be empty"

    with capture_debug_rows("server") as rows:
        await helpers._persist_native_policy_notice(conversation.id, store, reason)
        await helpers._persist_native_policy_notice(conversation.id, store, reason)

    [notice] = [row for row in rows if row.get("event_name") == "native_policy_not_enforced"]
    [item] = store.list_items(conversation.id, type="error").data
    assert isinstance(item.data, ErrorData)
    assert notice["session_id"] == conversation.id
    assert notice["level"] == "WARNING"
    assert notice["attributes"]["code"] == item.data.code == "native_policy_not_enforced"
    assert notice["message"] == item.data.message
    assert reason in notice["message"]
    published.assert_called_once_with(conversation.id, item.data)


@pytest.mark.asyncio
async def test_relay_persist_error_once_emits_debug_row() -> None:
    """_relay_persist_error_once logs an error_item_persisted debug row on success."""
    from unittest.mock import MagicMock

    from omnigent.entities.conversation import ConversationItem, ErrorData, NewConversationItem
    from omnigent.server.routes._sessions.helpers import _relay_persist_error_once

    # Minimal fake store: list_items returns nothing (no duplicate), append returns
    # a list with one ConversationItem so the function can complete.
    persisted_item = ConversationItem(
        id="item_test",
        type="error",
        status="completed",
        response_id="resp_test",
        created_at=1753900000,
        data=ErrorData(
            source="execution",
            code="pi_credentials_unresolved",
            message="credential warning; do not log this",
        ),
    )
    fake_store = MagicMock()
    fake_store.list_items.return_value = MagicMock(data=[])
    fake_store.append.return_value = [persisted_item]

    item = NewConversationItem(
        type="error",
        response_id="resp_test",
        data=ErrorData(
            source="execution",
            code="pi_credentials_unresolved",
            message="credential warning; do not log this",
        ),
    )

    with capture_debug_rows("server") as rows:
        result = await _relay_persist_error_once(fake_store, "conv_test", item)

    assert result == "persisted"
    persist_rows = [r for r in rows if r.get("event_name") == "error_item_persisted"]
    assert len(persist_rows) == 1
    row = persist_rows[0]
    assert row["session_id"] == "conv_test"
    assert row["attributes"]["code"] == "pi_credentials_unresolved"
    assert row["attributes"]["source"] == "execution"
    assert row["attributes"]["item_id"] == "item_test"
    assert row["attributes"]["response_id"] == "resp_test"
    # level is None for a destructive error; it must not appear in attributes.
    assert "level" not in row["attributes"] or row["attributes"]["level"] is None
    # message text must never reach the debug table
    assert "credential warning" not in str(row)
    assert "do not log" not in str(row)


def test_runner_disconnect_grace_exceeds_runner_worst_case_reconnect() -> None:
    """The grace must outlast the runner's worst-case jittered reconnect delay.

    Runners back off to ``_MAX_RECONNECT_DELAY_S`` with up to
    ``_RECONNECT_JITTER_FRACTION`` added jitter. If the grace is shorter than
    that ceiling the server marks the session failed before a runner at full
    backoff can reconnect. Pins the invariant so an inadvertent reduction of
    the constant is caught immediately.
    """
    from omnigent.runner.transports.ws_tunnel.serve import (
        _MAX_RECONNECT_DELAY_S,
        _RECONNECT_JITTER_FRACTION,
    )
    from omnigent.server.routes._sessions.orchestration import RUNNER_DISCONNECT_GRACE_S

    worst_case_reconnect_s = _MAX_RECONNECT_DELAY_S * (1 + _RECONNECT_JITTER_FRACTION)
    assert worst_case_reconnect_s < RUNNER_DISCONNECT_GRACE_S, (
        f"RUNNER_DISCONNECT_GRACE_S ({RUNNER_DISCONNECT_GRACE_S}s) must exceed "
        f"the runner worst-case reconnect delay "
        f"({_MAX_RECONNECT_DELAY_S} * (1 + {_RECONNECT_JITTER_FRACTION}) = "
        f"{worst_case_reconnect_s}s)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False], ids=["host-offline", "host-online"])
async def test_relay_leaves_a_turn_on_an_offline_host_to_the_disconnect_hold(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    held: bool,
) -> None:
    """
    A relay that loses a mid-turn runner whose host went offline does not fail it.

    The runner's disconnect task holds that turn until the host returns, so
    the relay records ``held_host_offline`` and publishes no failure. Otherwise
    the turn fails as before.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.RUNNER_DISCONNECT_GRACE_S",
        0.0,
    )
    probed: list[tuple[str, str]] = []

    async def probe(runner_id: str, session_id: str) -> bool:
        probed.append((runner_id, session_id))
        return held

    monkeypatch.setattr(orchestration, "_relay_turn_held_for_host", probe)
    caplog.set_level(logging.INFO)
    sessions_module._runner_relay_tasks.clear()
    gate = asyncio.Event()
    frames = ['data: {"type": "session.status", "status": "running"}\n\n']
    fake_runner = _ScriptedThenDropRunnerClient(frames, gate)
    store = _RecordingLabelStore()
    session_id = "2f3e4d5c6b7a8998a7b6c5d4e3f2a1b0"
    try:
        handle = await sessions_module._ensure_runner_relay_ready(
            session_id,
            "runner_host_offline",
            fake_runner,  # type: ignore[arg-type]
            conversation_store=store,  # type: ignore[arg-type]
        )
        assert handle is not None
        gate.set()
        await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)

        assert probed == [("runner_host_offline", session_id)]
        record = next(
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "runner_stream_disconnected"
        )
        error = sessions_module._last_task_error_from_labels(store.labels.get(session_id, {}))
        if held:
            assert record.attributes["decision"] == "held_host_offline"
            assert sessions_module._session_status_cache.get(session_id) == "running"
            assert error is None
        else:
            assert record.attributes["decision"] == "failed_mid_turn"
            assert sessions_module._session_status_cache.get(session_id) == "failed"
    finally:
        gate.set()
        handle = sessions_module._runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(handle.task, timeout=_TASK_TIMEOUT_S)
        sessions_module._runner_relay_tasks.clear()
        sessions_module._session_status_cache.pop(session_id, None)
        session_stream.close(session_id)


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    "outcome", ["unfinished", "idle", "completed", "failed", "cancelled", "waiting"]
)
@pytest.mark.asyncio
async def test_relay_persists_recoverable_turn_and_terminal_fence(
    db_uri: str, outcome: str, configured: bool, native: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from omnigent.server import session_live_state
    from omnigent.server.host_session_recovery import HostSessionRecoverer
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    store = SqlAlchemyConversationStore(db_uri)
    recoverer = HostSessionRecoverer(
        store, Mock(), Mock(), Mock(), Mock(), deployment_gate=lambda: False
    )
    monkeypatch.setattr(
        session_live_state, "_host_session_recoverer", recoverer if configured else None
    )
    conv = store.create_conversation(
        host_id="a" * 32,
        runner_id="runner",
        workspace="/workspace",
        labels={"omnigent.wrapper": "codex-native-ui"} if native else None,
    )
    release = asyncio.Event()
    release.set()
    events = [{"type": "response.in_progress", "response": {"id": "turn"}}]
    if outcome in {"idle", "waiting"}:
        events.append({"type": "session.status", "status": outcome, "response_id": "turn"})
    elif outcome != "unfinished":
        events.append({"type": f"response.{outcome}", "response": {"id": "turn"}})
    await _relay_runner_stream_once(
        conv.id, _ScriptedRunnerClient(release, events), store, runner_id="runner"
    )
    state = store.get_session_recovery(conv.id)
    if not configured or native:
        assert state is None
        return
    assert state.response_id == "turn"
    assert state.phase == ("active" if outcome in {"unfinished", "idle"} else "stopped")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["completed", "failed", "cancelled", "incomplete", "idle", "sticky-idle", "handoff"]
)
async def test_active_response_opener_is_immutable_and_cleared(db_uri: str, ending: str) -> None:
    import uuid

    from omnigent.server.routes._sessions import common
    from omnigent.server.routes._sessions.helpers import _publish_status
    from omnigent.server.routes._sessions.orchestration import _relinquish_session_live_state
    from tests._helpers.statements import recorded_statements
    from tests.server.test_factory_turn_actor import _deliver_runner_events, _forward_user_input

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    opener = await _forward_user_input(store, session.id)
    replacement = uuid.uuid4().hex
    response_id = f"resp_{uuid.uuid4().hex}"
    cache = getattr(common, "_session_response_opener_cache", {})
    try:
        with recorded_statements(db_uri) as statements:
            await _deliver_runner_events(
                store,
                session.id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": response_id},
                        "persisted_item_id": opener,
                    },
                    {
                        "type": "response.in_progress",
                        "response": {"id": response_id},
                        "persisted_item_id": replacement,
                    },
                ],
            )
        assert cache.get(session.id) == (response_id, opener)
        assert not statements, statements
        if ending == "handoff":
            _relinquish_session_live_state(session.id)
        elif ending in {"idle", "sticky-idle"}:
            if ending == "sticky-idle":
                _publish_status(session.id, "failed", persist_live_status=False)
                await _deliver_runner_events(
                    store,
                    session.id,
                    [
                        {
                            "type": "response.in_progress",
                            "response": {"id": response_id},
                            "persisted_item_id": opener,
                        }
                    ],
                )
            _publish_status(session.id, "idle", persist_live_status=False)
        else:
            await _deliver_runner_events(
                store,
                session.id,
                [
                    {
                        "type": f"response.{ending}",
                        "response": {"id": response_id, "status": ending},
                    }
                ],
            )
        assert cache.get(session.id) is None
    finally:
        _relinquish_session_live_state(session.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("echo", [None, "not-an-id", "g" * 32, "a" * 33, 123])
async def test_new_response_replaces_the_old_opener_without_inheriting_it(
    db_uri: str, echo: Any
) -> None:

    from omnigent.server.routes._sessions import common
    from omnigent.server.routes._sessions.orchestration import _relinquish_session_live_state
    from tests.server.test_factory_turn_actor import _deliver_runner_events, _forward_user_input

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    opener = await _forward_user_input(store, session.id)
    cache = getattr(common, "_session_response_opener_cache", {})
    try:
        await _deliver_runner_events(
            store,
            session.id,
            [
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_first"},
                    "persisted_item_id": opener,
                }
            ],
        )
        assert cache.get(session.id) == ("resp_first", opener)
        await _forward_user_input(store, session.id, stable_id=opener)
        await _deliver_runner_events(
            store,
            session.id,
            [
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_next"},
                    "persisted_item_id": echo,
                },
                {
                    "type": "response.in_progress",
                    "response": {"id": "resp_next"},
                    "persisted_item_id": opener,
                },
            ],
        )
        assert cache.get(session.id) == ("resp_next", None)
    finally:
        _relinquish_session_live_state(session.id)


@pytest.mark.asyncio
async def test_forwarded_opener_ids_are_bounded_and_consumed(db_uri: str) -> None:
    from omnigent.server.routes._sessions import common
    from omnigent.server.routes._sessions.orchestration import _relinquish_session_live_state
    from tests.server.test_factory_turn_actor import _deliver_runner_events, _forward_user_input

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    try:
        ids = [await _forward_user_input(store, session.id) for _ in range(17)]
        forwarded = getattr(common, "_session_forwarded_input_ids", {}).get(session.id)
        assert forwarded is not None and list(forwarded) == ids[-16:]
        for response_id, item_id, expected in (
            ("resp_evicted", ids[0], None),
            ("resp_accepted", ids[-1], ids[-1]),
            ("resp_consumed", ids[-1], None),
        ):
            await _deliver_runner_events(
                store,
                session.id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": response_id},
                        "persisted_item_id": item_id,
                    }
                ],
            )
            assert common._session_response_opener_cache.get(session.id) == (response_id, expected)
    finally:
        _relinquish_session_live_state(session.id)


# The relay's turn end, as a server activity observer sees it.

_Step = dict[str, Any] | float | Callable[[], None]


class _FakeClock:
    """The turn timer's monotonic clock. Only a script step moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def turn_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    """A fake clock for the turn timer alone; the event loop keeps its real clock."""
    clock = _FakeClock()
    monkeypatch.setattr(activity_reporting, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock


class _TimedStreamResponse(_ScriptedStreamResponse):
    """A scripted stream whose steps are events, clock moves in seconds, or callbacks.

    The relay handles each event before it reads the next chunk, so a step runs
    once every event before it has been handled.
    """

    def __init__(self, steps: list[_Step], clock: _FakeClock | None) -> None:
        release = asyncio.Event()
        release.set()
        super().__init__(release, [])
        self._steps = steps
        self._clock = clock

    async def aiter_text(self) -> AsyncIterator[str]:
        yield 'data: {"type": "session.heartbeat"}\n\n'
        for step in self._steps:
            if isinstance(step, dict):
                yield f"data: {json.dumps(step)}\n\n"
            elif isinstance(step, float):
                assert self._clock is not None, "a script that moves the clock needs turn_clock"
                self._clock.now += step
            else:
                step()
        yield "data: [DONE]\n\n"


class _TimedRunnerClient:
    """A runner client whose stream replays *steps*."""

    def __init__(self, steps: list[_Step], clock: _FakeClock | None) -> None:
        self._steps = steps
        self._clock = clock

    def stream(self, method: str, path: str, *, timeout: Any) -> _TimedStreamResponse:
        del method, path, timeout
        return _TimedStreamResponse(self._steps, self._clock)


async def _relay_steps(
    store: SqlAlchemyConversationStore,
    session_id: str,
    steps: list[_Step],
    clock: _FakeClock | None = None,
) -> None:
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    await _relay_runner_stream_once(
        session_id, cast(httpx.AsyncClient, _TimedRunnerClient(steps, clock)), store
    )


async def _relay_and_collect(
    store: SqlAlchemyConversationStore, session_id: str, steps: list[_Step]
) -> tuple[list[dict[str, Any]], list[tuple[str, str | None]]]:
    """Relay *steps*; return the published events and the stored items' types and roles.

    The session id becomes ``<session>`` and store-assigned ids become ``<id>``, so
    two sessions' runs of one script compare equal.
    """
    from omnigent.runtime import session_stream

    async with contextlib.aclosing(session_stream.subscribe(session_id, ready_event={})) as live:
        await anext(live)
        await _relay_steps(store, session_id, steps)
        session_stream.close(session_id)
        published = [event async for event in live]
    stored = store.list_items(session_id).data
    ids = {item.id for item in stored}
    text = json.dumps(published).replace(session_id, "<session>")
    for item_id in ids:
        text = text.replace(item_id, "<id>")
    return json.loads(text), [(item.type, getattr(item.data, "role", None)) for item in stored]


def _in_progress(response_id: str | None = "resp_turn") -> dict[str, Any]:
    response: dict[str, Any] = {"model": "test"}
    if response_id is not None:
        response["id"] = response_id
    return {"type": "response.in_progress", "response": response}


def _delta(text: str = "Looking.") -> dict[str, Any]:
    return {"type": "response.output_text.delta", "delta": text}


def _item_done(item_type: str, n: int) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": f"{item_type}_{n}",
        "type": item_type,
        "status": "completed",
        "call_id": f"call_{n}",
    }
    if item_type == "function_call":
        item |= {"name": "search", "arguments": "{}", "agent": "test"}
    else:
        item["output"] = "found"
    return {"type": "response.output_item.done", "item": item}


def _terminal(
    outcome: str = "completed", response_id: str = "resp_turn", **response: Any
) -> dict[str, Any]:
    return {
        "type": f"response.{outcome}",
        "response": {"id": response_id, "status": outcome, **response},
    }


_UNDELIVERED_FAILURE: dict[str, Any] = {
    "type": "response.failed",
    "response": {"error": {"code": "not_signed_in", "undelivered": True}},
}

_TURN_USAGE = {
    "input_tokens": 300,
    "output_tokens": 40,
    "cache_read_input_tokens": 7,
    "cache_creation_input_tokens": 3,
    "model": "claude-sonnet-5",
}


def _timings(observer: RecordingObserver) -> list[tuple[Any, ...]]:
    return [
        (
            turn.response_id,
            turn.terminal_event,
            turn.duration_ms,
            turn.time_to_first_token_ms,
            turn.tool_call_count,
        )
        for turn in observer.of(TurnEnded)
    ]


class _RaisingTakes(RecordingObserver):
    """Its ``takes`` raises *exc*, at stream start or only at a turn end."""

    def __init__(self, exc: BaseException | None = None, *, at_turn_end: bool = False) -> None:
        super().__init__()
        self.exc = exc if exc is not None else RuntimeError("takes failed")
        self.at_turn_end = at_turn_end

    def takes(
        self,
        activity_type: type[ServerActivity],
        *,
        observed_at: str | None = None,
        session_id: str | None = None,
        response_id: str | None = None,
    ) -> bool:
        if self.at_turn_end and session_id is None:
            return True
        raise self.exc


class _RaisingHandle(RecordingObserver):
    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    def handle(self, activity: ServerActivity) -> None:
        super().handle(activity)
        raise self.exc


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "incomplete"])
@pytest.mark.asyncio
async def test_relay_turn_end_reports_usage_timing_and_tool_count(
    db_uri: str, activity_reports: RecordingObserver, turn_clock: _FakeClock, outcome: str
) -> None:
    """Each delivered terminal is one ``TurnEnded``, timed from its turn's first in_progress.

    The observer has no ``takes``, so it takes the relay's turn ends.
    """
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    session = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    store.update_conversation(session.id, model_override="claude-opus-5")
    error = (
        {"error": {"code": "rate_limited", "message": "Slow down."}} if outcome == "failed" else {}
    )
    await _relay_steps(
        store,
        session.id,
        [
            _in_progress(),
            0.25,
            _delta(),
            0.5,
            _delta(" Found it."),
            _item_done("function_call", 1),
            _item_done("function_call_output", 1),
            _item_done("function_call", 2),
            0.75,
            _terminal(outcome, usage=_TURN_USAGE, **error),
            {"type": "session.status", "status": "failed" if outcome == "failed" else "idle"},
        ],
        turn_clock,
    )

    facts = store.get_activity_facts(session.id, with_usage=True)
    assert facts is not None
    [turn] = activity_reports.of(TurnEnded)
    assert turn == TurnEnded(
        session_id=session.id,
        http_status=None,
        response_id="resp_turn",
        terminal_event=f"response.{outcome}",
        observed_at="stream",
        session=SessionFacts.of_projection(facts),
        session_read_error=None,
        usage=TurnUsage(
            model="claude-sonnet-5",
            input_tokens=300,
            output_tokens=40,
            cache_read_input_tokens=7,
            cache_creation_input_tokens=3,
        ),
        session_usage=UsageTotals.of(facts.session_usage),
        error_code="rate_limited" if outcome == "failed" else None,
        duration_ms=1500,
        time_to_first_token_ms=250,
        tool_call_count=2,
    )
    assert turn.session is not None
    assert (turn.session.kind, turn.session.parent_id, turn.session.model_override) == (
        "sub_agent",
        parent.id,
        "claude-opus-5",
    )
    # The totals are read after the relay added this turn's usage.
    assert turn.session_usage is not None
    assert (turn.session_usage.input_tokens, turn.session_usage.output_tokens) == (300, 40)
    assert turn.session_usage.models == ("claude-sonnet-5",)


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        pytest.param(
            [_in_progress(), 1.0, _in_progress(), 0.5, _delta(), 0.5, _terminal()],
            [("resp_turn", "response.completed", 2000, 1500, 0)],
            id="a second in_progress does not re-arm",
        ),
        pytest.param(
            [_delta(), _item_done("function_call", 1), 1.0, _in_progress(), 2.0, _terminal()],
            [("resp_turn", "response.completed", 2000, None, 0)],
            id="a delta or function call before arming counts nothing",
        ),
        pytest.param(
            [_delta(), _item_done("function_call", 1), 1.0, _terminal()],
            [("resp_turn", "response.completed", None, None, None)],
            id="a never-armed terminal has no timings",
        ),
        pytest.param(
            [
                _in_progress("resp_one"),
                0.25,
                _delta(),
                _item_done("function_call", 1),
                0.75,
                _terminal(response_id="resp_one"),
                5.0,
                _delta(),
                _item_done("function_call", 2),
                1.0,
                _in_progress("resp_two"),
                2.0,
                _terminal("cancelled", response_id="resp_two"),
                1.0,
                _terminal(response_id="resp_three"),
            ],
            [
                ("resp_one", "response.completed", 1000, 250, 1),
                ("resp_two", "response.cancelled", 2000, None, 0),
                ("resp_three", "response.completed", None, None, None),
            ],
            id="each delivered terminal resets the timer",
        ),
    ],
)
@pytest.mark.asyncio
async def test_relay_turn_timer_rules(
    db_uri: str,
    activity_reports: RecordingObserver,
    turn_clock: _FakeClock,
    steps: list[_Step],
    expected: list[tuple[Any, ...]],
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    await _relay_steps(store, session.id, steps, turn_clock)
    assert _timings(activity_reports) == expected


@pytest.mark.asyncio
async def test_relay_failed_undelivered_terminal_reports_nothing_and_keeps_the_timer(
    db_uri: str, activity_reports: RecordingObserver, turn_clock: _FakeClock
) -> None:
    """A failure the harness never received is skipped before the report.

    So the turn stays armed, and the later terminal is timed from its first in_progress.
    """
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    await _relay_steps(
        store,
        session.id,
        [
            # No response id yet, so the relay treats the undelivered failure as nobody's turn.
            _in_progress(None),
            0.25,
            _delta(),
            0.75,
            _UNDELIVERED_FAILURE,
            _item_done("function_call", 1),
            1.0,
            _terminal(),
        ],
        turn_clock,
    )
    assert _timings(activity_reports) == [("resp_turn", "response.completed", 2000, 250, 1)]


@pytest.mark.parametrize(
    "response",
    [
        pytest.param({}, id="no usage"),
        pytest.param(
            {"usage": {"input_tokens": 5, "output_tokens": 1, "model": "<synthetic>"}},
            id="no concrete model",
        ),
    ],
)
@pytest.mark.asyncio
async def test_relay_turn_end_reads_the_session_without_a_reported_model(
    db_uri: str, activity_reports: RecordingObserver, response: dict[str, Any]
) -> None:
    """The facts come from the narrow read even when the terminal names no model to persist."""
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    store.update_conversation(session.id, model_override="claude-opus-5")
    await _relay_steps(store, session.id, [_in_progress(), _terminal(**response)])

    conv = store.get_conversation(session.id)
    assert conv is not None
    assert conv.reported_model is None
    facts = store.get_activity_facts(session.id, with_usage=True)
    assert facts is not None
    [turn] = activity_reports.of(TurnEnded)
    assert turn.session == SessionFacts.of_projection(facts)
    assert turn.session is not None
    assert turn.session.model_override == "claude-opus-5"
    assert turn.session_read_error is None
    assert turn.usage == TurnUsage.of(response.get("usage"))
    assert turn.session_usage == UsageTotals.of(facts.session_usage)


@pytest.mark.parametrize(
    ("failure", "read_error"),
    [
        pytest.param(OperationalError("SELECT", {}, Exception("db down")), "OperationalError"),
        # A leak would read as a lost runner transport, which the relay handles.
        pytest.param(ConnectionError("db down"), "ConnectionError"),
        pytest.param(None, None, id="no session"),
    ],
)
@pytest.mark.asyncio
async def test_relay_turn_end_reports_when_the_session_read_fails_or_finds_none(
    db_uri: str,
    activity_reports: RecordingObserver,
    turn_clock: _FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception | None,
    read_error: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()

    def read(conversation_id: str, *, with_usage: bool = False) -> None:
        assert (conversation_id, with_usage) == (session.id, True)
        if failure is not None:
            raise failure

    monkeypatch.setattr(store, "get_activity_facts", read)
    caplog.set_level(logging.DEBUG, logger=activity_reporting.__name__)
    await _relay_steps(
        store,
        session.id,
        [_in_progress(), 1.0, _terminal(usage=_TURN_USAGE), _in_progress("resp_next")],
        turn_clock,
    )

    [turn] = activity_reports.of(TurnEnded)
    assert (turn.session, turn.session_usage, turn.session_read_error) == (None, None, read_error)
    assert turn.usage == TurnUsage.of(_TURN_USAGE)
    assert turn.duration_ms == 1000
    # The relay went on to the next turn.
    from omnigent.server.routes._sessions.common import _session_active_response_cache

    assert _session_active_response_cache.get(session.id) == "resp_next"
    assert "db down" not in caplog.text


def _declines_stream_turn_ends(call: TakesCall) -> bool:
    return not (call.activity_type is TurnEnded and call.observed_at == "stream")


@pytest.mark.parametrize(
    ("make_observer", "taken"),
    [
        pytest.param(lambda: SelectiveObserver(_declines_stream_turn_ends), False, id="declines"),
        pytest.param(lambda: SelectiveObserver(lambda *_: True), True, id="takes"),
        pytest.param(RecordingObserver, True, id="no takes"),
        pytest.param(_RaisingTakes, False, id="takes raises"),
    ],
)
@pytest.mark.asyncio
async def test_relay_asks_at_stream_start_and_at_each_delivered_terminal(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_observer: Callable[[], RecordingObserver],
    taken: bool,
) -> None:
    """Declined at stream start, the relay makes no timer, no read and no further ask.

    Its output is then as with no observer. Taken, the relay asks again with the turn's
    key at each delivered terminal, and reads once for each one taken.
    """
    store = SqlAlchemyConversationStore(db_uri)
    steps: list[_Step] = [
        _in_progress("resp_one"),
        _delta(),
        _item_done("function_call", 1),
        _terminal(response_id="resp_one", usage=_TURN_USAGE),
        _UNDELIVERED_FAILURE,
        _in_progress("resp_two"),
        _terminal("failed", response_id="resp_two", error={"code": "rate_limited"}),
        {"type": "session.status", "status": "failed"},
    ]
    baseline = await _relay_and_collect(store, store.create_conversation().id, steps)

    observer = make_observer()
    activity_reporting.install_server_activity_observer(observer)
    timers = Mock(wraps=activity_reporting.RelayTurnTimer)
    monkeypatch.setattr(activity_reporting, "RelayTurnTimer", timers)
    session_id = store.create_conversation().id
    reads = Mock(wraps=store.get_activity_facts)
    monkeypatch.setattr(store, "get_activity_facts", reads)
    caplog.set_level(logging.WARNING, logger=activity_reporting.__name__)
    observed = await _relay_and_collect(store, session_id, steps)

    assert observed == baseline
    if isinstance(observer, SelectiveObserver):
        assert observer.takes_calls == [TakesCall(TurnEnded, "stream")] + (
            [
                TakesCall(TurnEnded, "stream", session_id, "resp_one"),
                TakesCall(TurnEnded, "stream", session_id, "resp_two"),
            ]
            if taken
            else []
        )
    assert timers.call_count == (1 if taken else 0)
    assert reads.call_count == (2 if taken else 0)
    assert [t.response_id for t in observer.of(TurnEnded)] == (
        ["resp_one", "resp_two"] if taken else []
    )
    warnings = [r for r in caplog.records if r.name == activity_reporting.__name__]
    assert len(warnings) == (1 if isinstance(observer, _RaisingTakes) else 0)


@pytest.mark.asyncio
async def test_relay_turn_end_declined_at_the_terminal_reads_nothing_and_resets_the_timer(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, turn_clock: _FakeClock
) -> None:
    """A declined terminal costs no read and no report. A taken one costs one of each.

    The declined turn still resets the timer, so the next turn is timed from its own
    in_progress.
    """
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    observer = SelectiveObserver(lambda call: call.response_id != "resp_one")
    activity_reporting.install_server_activity_observer(observer)
    reads = Mock(wraps=store.get_activity_facts)
    monkeypatch.setattr(store, "get_activity_facts", reads)
    await _relay_steps(
        store,
        session_id,
        [
            _in_progress("resp_one"),
            1.0,
            _terminal(response_id="resp_one"),
            0.5,
            _in_progress("resp_two"),
            2.0,
            _terminal(response_id="resp_two"),
        ],
        turn_clock,
    )
    assert observer.takes_calls == [
        TakesCall(TurnEnded, "stream"),
        TakesCall(TurnEnded, "stream", session_id, "resp_one"),
        TakesCall(TurnEnded, "stream", session_id, "resp_two"),
    ]
    assert [(c.args, c.kwargs) for c in reads.call_args_list] == [
        ((session_id,), {"with_usage": True})
    ]
    assert _timings(observer) == [("resp_two", "response.completed", 2000, None, 0)]


@pytest.mark.asyncio
async def test_relay_asks_a_terminal_without_a_response_id_with_none(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    observer = SelectiveObserver(lambda _call: True)
    activity_reporting.install_server_activity_observer(observer)
    await _relay_steps(
        store,
        session_id,
        [_in_progress(None), {"type": "response.completed", "response": {"status": "completed"}}],
    )
    assert observer.takes_calls == [
        TakesCall(TurnEnded, "stream"),
        TakesCall(TurnEnded, "stream", session_id, None),
    ]
    assert [t.response_id for t in observer.of(TurnEnded)] == [None]


@pytest.mark.asyncio
async def test_relay_turn_end_whose_ask_raises_reads_nothing_and_relays_on(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    observer = _RaisingTakes(at_turn_end=True)
    activity_reporting.install_server_activity_observer(observer)
    reads = Mock(wraps=store.get_activity_facts)
    monkeypatch.setattr(store, "get_activity_facts", reads)
    caplog.set_level(logging.WARNING, logger=activity_reporting.__name__)
    await _relay_steps(store, session_id, [_in_progress(), _terminal(), _in_progress("resp_next")])
    assert reads.call_count == 0
    assert observer.activities == []
    assert [r.getMessage() for r in caplog.records if r.name == activity_reporting.__name__] == [
        "server activity observer's takes failed for omnigent.turn.ended"
    ]
    from omnigent.server.routes._sessions.common import _session_active_response_cache

    assert _session_active_response_cache.get(session_id) == "resp_next"


@pytest.mark.asyncio
async def test_relay_turn_end_whose_ask_is_cancelled_propagates_before_any_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    observer = _RaisingTakes(asyncio.CancelledError(), at_turn_end=True)
    activity_reporting.install_server_activity_observer(observer)
    reads = Mock(wraps=store.get_activity_facts)
    monkeypatch.setattr(store, "get_activity_facts", reads)
    with pytest.raises(asyncio.CancelledError):
        await _relay_steps(
            store, session_id, [_in_progress(), _terminal(), _in_progress("resp_next")]
        )
    assert reads.call_count == 0
    assert observer.activities == []


@pytest.mark.asyncio
async def test_relay_with_the_default_observer_makes_no_timer_and_no_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    activity_reporting.install_server_activity_observer(None)
    timers = Mock(wraps=activity_reporting.RelayTurnTimer)
    monkeypatch.setattr(activity_reporting, "RelayTurnTimer", timers)
    reads = Mock(wraps=store.get_activity_facts)
    monkeypatch.setattr(store, "get_activity_facts", reads)
    await _relay_steps(store, session_id, [_in_progress(), _terminal(usage=_TURN_USAGE)])
    assert timers.call_count == 0
    assert reads.call_count == 0


@pytest.mark.asyncio
async def test_relay_turn_end_that_cannot_be_built_asks_nothing(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The activity is built before the terminal's ask, so a True answer is never dropped."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    observer = SelectiveObserver(lambda _call: True)
    activity_reporting.install_server_activity_observer(observer)
    reads = Mock(wraps=store.get_activity_facts)
    monkeypatch.setattr(store, "get_activity_facts", reads)

    def unreadable_usage(_raw: object) -> TurnUsage | None:
        raise ValueError("unreadable usage")

    monkeypatch.setattr(activity_reporting.TurnUsage, "of", unreadable_usage)
    caplog.set_level(logging.WARNING, logger=activity_reporting.__name__)
    await _relay_steps(
        store, session_id, [_in_progress(), _terminal(usage=_TURN_USAGE), _in_progress("next")]
    )
    assert observer.takes_calls == [TakesCall(TurnEnded, "stream")]
    assert reads.call_count == 0
    assert observer.activities == []
    assert [r.getMessage() for r in caplog.records if r.name == activity_reporting.__name__] == [
        "server activity: relay turn end not built"
    ]


@pytest.mark.asyncio
async def test_relay_turn_end_lets_a_cancelled_observer_propagate(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    observer = _RaisingHandle(asyncio.CancelledError())
    activity_reporting.install_server_activity_observer(observer)
    with pytest.raises(asyncio.CancelledError):
        await _relay_steps(
            store, session.id, [_in_progress(), _terminal(), _in_progress("resp_next")]
        )
    assert [t.response_id for t in observer.of(TurnEnded)] == ["resp_turn"]
    from omnigent.server.routes._sessions.common import _session_active_response_cache

    # Nothing after the cancelled report was relayed.
    assert _session_active_response_cache.get(session.id) != "resp_next"


@pytest.mark.asyncio
async def test_relay_turn_end_logs_an_observer_error_and_relays_on(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    observer = _RaisingHandle(RuntimeError("observer failed"))
    activity_reporting.install_server_activity_observer(observer)
    caplog.set_level(logging.WARNING, logger=activity_reporting.__name__)
    await _relay_steps(
        store,
        session.id,
        [
            _in_progress("resp_one"),
            _terminal(response_id="resp_one"),
            _in_progress("resp_two"),
            _terminal(response_id="resp_two"),
        ],
    )
    assert [t.response_id for t in observer.of(TurnEnded)] == ["resp_one", "resp_two"]
    assert len([r for r in caplog.records if r.name == activity_reporting.__name__]) == 2


@pytest.mark.parametrize("replacement", ["removed", "replaced"])
@pytest.mark.asyncio
async def test_relay_turn_end_goes_to_the_observer_installed_at_the_terminal(
    db_uri: str, turn_clock: _FakeClock, replacement: str
) -> None:
    """The stream's timer outlives an observer change; the terminal asks whoever is installed.

    Removed mid-turn, the do-nothing default answers the terminal's ask, so there is no
    read and no report.
    """
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    first, second = RecordingObserver(), RecordingObserver()
    activity_reporting.install_server_activity_observer(first)
    await _relay_steps(
        store,
        session.id,
        [
            _in_progress(),
            0.5,
            lambda: activity_reporting.install_server_activity_observer(
                second if replacement == "replaced" else None
            ),
            0.5,
            _terminal(),
        ],
        turn_clock,
    )
    assert first.activities == []
    assert _timings(second) == (
        [("resp_turn", "response.completed", 1000, None, 0)] if replacement == "replaced" else []
    )


_TURN_END_BUDGET_STEPS: list[_Step] = [
    _in_progress(),
    _delta(),
    _terminal(usage=_TURN_USAGE),
    {"type": "session.status", "status": "idle"},
]


# Measured on main (before the relay reported turn ends) for _TURN_END_BUDGET_STEPS,
# with the same two pins as the test below.
_MAIN_TURN_END_STATEMENTS = 41


@pytest.mark.asyncio
async def test_relay_turn_end_statement_budget(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the do-nothing default, a turn end runs main's statements.

    An observer that declines stream turn ends runs the same ones. One that takes
    them adds the narrow projection alone, which reads neither session state nor labels.
    """
    # Pin the two things that otherwise move the count. An agent store left by an
    # earlier test turns on the relay's output-policy read, and a new wall-clock
    # second between create and append adds an updated_at write.
    from omnigent.db.utils import now_epoch

    frozen = now_epoch()
    monkeypatch.setattr("omnigent.runtime._globals._agent_store", None)
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: frozen
    )
    store = SqlAlchemyConversationStore(db_uri)

    async def turn_end_statements(observer: SelectiveObserver | None) -> list[str]:
        session_id = store.create_conversation().id
        activity_reporting.install_server_activity_observer(observer)
        with recorded_statements(db_uri) as statements:
            await _relay_steps(store, session_id, _TURN_END_BUDGET_STEPS)
        return statements

    default = await turn_end_statements(None)
    declined = await turn_end_statements(SelectiveObserver(_declines_stream_turn_ends))
    taken = await turn_end_statements(SelectiveObserver(lambda *_: True))

    assert len(default) == _MAIN_TURN_END_STATEMENTS, default
    assert declined == default
    assert not Counter(default) - Counter(taken)
    added = list((Counter(taken) - Counter(default)).elements())
    selects = [s for s in added if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2, added
    assert all(s.lstrip().upper().startswith(("SELECT", "PRAGMA")) for s in added), added
    joined = "\n".join(selects).lower()
    assert "session_state" not in joined
    assert "labels" not in joined
    assert "session_usage" in joined
