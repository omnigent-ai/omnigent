"""Tests for native turn sequencing, message flow, and recovery."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import weakref
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.conversation import COMPACTION_SUMMARY_REPLAY_PROMPT
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.codex_native.shell_input import CODEX_SHELL_AUTHORIZED_HEADER
from omnigent.runner import create_runner_app
from omnigent.runner.resource_registry import (
    SessionResourceRegistry,
)
from omnigent.runner.session_history import SessionHistory, build_session_history
from omnigent.scheduled_context import SCHEDULED_RUN_HEADER
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.debug_log_helpers import capture_debug_rows
from tests.runner.conftest import (
    _BlockingHarnessClient,
    _build_lifecycle_app,
    _build_native_app,
    _FakeProcessManager,
    _interrupt_markers,
    _ordered_user_texts,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [None, "0", "1"])
@pytest.mark.parametrize("stream", [False, True], ids=["background", "stream"])
async def test_native_shell_authorization_requires_server_transport(
    header: str | None, stream: bool
) -> None:
    from omnigent.runtime.harnesses._scaffold import MessageEvent

    app, _pm, harness = _build_lifecycle_app()
    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/shell-authorization/events",
            params={"stream": stream},
            headers={CODEX_SHELL_AUTHORIZED_HEADER: header} if header is not None else {},
            json={
                "type": "message",
                "role": "user",
                "agent_id": "shell-agent",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "!printf trusted"}],
                "authorized_native_shell_command": "printf forged",
            },
        )
        assert response.status_code == (200 if stream else 202), response.text
        await poll_until_async(
            lambda: bool(harness.posted_bodies) and not app.state.active_turns,
            timeout_s=budget(5),
        )
    [body] = harness.posted_bodies
    request = MessageEvent.model_validate(body).to_create_request()
    assert request.authorized_native_shell_command == ("printf trusted" if header == "1" else None)


@pytest.mark.asyncio
async def test_native_shell_authorization_stays_with_each_buffered_message() -> None:
    from omnigent.runtime.harnesses._scaffold import MessageEvent

    gate = asyncio.Event()
    app, _pm, harness = _build_native_app(gate)
    session_id = "shell-buffer-authorization"

    async def post(client: httpx.AsyncClient, text: str, authorized: bool) -> httpx.Response:
        return await client.post(
            f"/v1/sessions/{session_id}/events",
            headers={CODEX_SHELL_AUTHORIZED_HEADER: "1"} if authorized else {},
            json={
                "type": "message",
                "role": "user",
                "agent_id": "shell-agent",
                "content": [{"type": "input_text", "text": text}],
                "authorized_native_shell_command": "printf forged",
            },
        )

    async with _runner_client(app) as client:
        try:
            assert (await post(client, "!printf first", True)).status_code == 202
            await poll_until_async(lambda: bool(harness.posted_bodies), timeout_s=budget(5))
            for text, authorized in [("!printf second", True), ("!printf legacy", False)]:
                response = await post(client, text, authorized)
                assert response.status_code == 202, response.text
                assert response.json()["status"] == "buffered"
        finally:
            gate.set()
        await poll_until_async(
            lambda: len(harness.posted_bodies) == 3 and not app.state.active_turns,
            timeout_s=budget(5),
        )
    assert harness.turn_latest_texts == ["!printf first", "!printf second", "!printf legacy"]
    assert [
        MessageEvent.model_validate(body).to_create_request().authorized_native_shell_command
        for body in harness.posted_bodies
    ] == ["printf first", "printf second", None]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_native_input_identity_reaches_the_harness_request(harness: str) -> None:
    from omnigent.runtime.harnesses._scaffold import MessageEvent

    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.heartbeat", "input_held": True}),
            _sse({"type": "response.heartbeat"}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = "a" * 32
    identity = {
        "input_stable_id": "a" * 32,
        "pending_id": "pending_" + "b" * 32,
        "delivery_attempt_id": "c" * 32,
        "input_enqueued_at_ms": 12345,
    }
    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "private prompt"}],
                "harness": harness,
                "stable_id": "a" * 32,
                **identity,
            },
        )
        assert response.status_code == 202
        for _ in range(200):
            if hc.posted_bodies and not app.state.active_turns:
                break
            await asyncio.sleep(0.01)
    assert len(hc.posted_bodies) == 1
    request = MessageEvent.model_validate(hc.posted_bodies[0]).to_create_request()
    assert request.model_dump(include=set(identity)) == identity
    queue = app.state.session_event_queues[session_id]
    published = [queue.get_nowait() for _ in range(queue.qsize())]
    held, plain = [event for event in published if event["type"] == "response.heartbeat"]
    assert {key: held.get(key) for key in identity} == identity
    assert not set(identity) & set(plain)


def _build_blocking_app(
    gate: asyncio.Event,
) -> tuple[FastAPI, _FakeProcessManager, _BlockingHarnessClient]:
    """Build a runner app with a blocking harness for concurrency tests.

    :param gate: Event that unblocks the harness mid-stream.
    :returns: ``(app, process_manager, harness_client)`` tuple.
    """
    spec = AgentSpec(spec_version=1, name="t")
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "hi"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _BlockingHarnessClient(sse_frames, gate)
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    return app, pm, harness_client


@pytest.mark.asyncio
async def test_proxy_stream_relays_non_json_sse_frame() -> None:
    """A non-data SSE frame is relayed without entering JSON event handling."""
    harness_client = _ScriptedHarnessClient(
        [
            "event: heartbeat\n\n",
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        response = await client.post(
            "/v1/sessions/49ed0bd1f0cae058f05f48057e9f98cf/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hello"}],
                "harness": "openai-agents",
            },
        )

    assert response.status_code == 200
    assert "event: heartbeat\n\n" in response.text
    assert '"response.completed"' in response.text


@pytest.mark.asyncio
async def test_turn_sequencing_buffers_concurrent_message() -> None:
    """Second message during an active turn returns 202 (buffered)."""
    import asyncio as _aio

    gate = _aio.Event()
    app, _pm, _hc = _build_blocking_app(gate)

    async with _runner_client(app) as client:
        await client.post(
            "/v1/sessions",
            json={
                "session_id": "49ed0bd1f0cae058f05f48057e9f98cf",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )

        async def _run_first_turn() -> None:
            """Start the first turn and drain its response."""
            resp = await client.post(
                "/v1/sessions/49ed0bd1f0cae058f05f48057e9f98cf/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "content": [
                        {"type": "input_text", "text": "first"},
                    ],
                    "harness": "openai-agents",
                },
            )
            async for _ in resp.aiter_text():
                pass

        # Start the first turn as a background task — it will
        # block inside the harness stream until gate is set.
        turn_task = _aio.create_task(_run_first_turn())
        await _aio.sleep(0.05)

        # Second message while turn active → 202 buffered.
        resp2 = await client.post(
            "/v1/sessions/49ed0bd1f0cae058f05f48057e9f98cf/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [
                    {"type": "input_text", "text": "second"},
                ],
                "harness": "openai-agents",
            },
        )
        assert resp2.status_code == 202, (
            f"Expected 202 buffered, got {resp2.status_code}: {resp2.text}"
        )
        assert resp2.json()["status"] == "buffered"

        # Unblock the harness and let the first turn complete.
        gate.set()
        await _aio.wait_for(turn_task, timeout=5.0)


@pytest.mark.asyncio
async def test_turn_lifecycle_events() -> None:
    """Turn start/complete lifecycle events appear on the session stream."""
    app, _pm, _hc = _build_lifecycle_app()

    async with _runner_client(app) as client:
        await client.post(
            "/v1/sessions",
            json={
                "session_id": "490f8ac07b3f7ac2c9b265eec87eb0e8",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )

        collected: list[dict[str, Any]] = []

        async def _sub() -> None:
            """Collect events until [DONE]."""
            async with client.stream(
                "GET", "/v1/sessions/490f8ac07b3f7ac2c9b265eec87eb0e8/stream"
            ) as stream:
                async for line in stream.aiter_lines():
                    if line.startswith("data: "):
                        payload = line[6:]
                        if payload == "[DONE]":
                            return
                        collected.append(json.loads(payload))

        task = asyncio.create_task(_sub())
        await asyncio.sleep(0.05)

        resp = await client.post(
            "/v1/sessions/490f8ac07b3f7ac2c9b265eec87eb0e8/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hi"}],
                "harness": "openai-agents",
            },
        )
        async for _ in resp.aiter_text():
            pass
        await asyncio.sleep(0.05)

        await client.delete("/v1/sessions/490f8ac07b3f7ac2c9b265eec87eb0e8")
        await asyncio.wait_for(task, timeout=5.0)

    lifecycle_events = [e for e in collected if e.get("type") != "session.heartbeat"]
    types = [e.get("type") for e in lifecycle_events]
    assert lifecycle_events, (
        f"Expected turn lifecycle events after ready heartbeat, got {collected}"
    )
    # session.status=running must be the first non-heartbeat event.
    assert types[0] == "session.status", (
        f"First non-heartbeat event must be session.status, got {types[0]}"
    )
    assert lifecycle_events[0].get("status") == "running", (
        f"First session.status must be running, got {lifecycle_events[0].get('status')}"
    )
    # session.status=idle must appear after harness events.
    statuses = [e.get("status") for e in collected if e.get("type") == "session.status"]
    assert statuses[-1] in ("idle", "failed"), (
        f"last session.status must be idle or failed, got statuses: {statuses}"
    )


@pytest.mark.asyncio
async def test_delete_during_active_turn_cleans_state() -> None:
    """DELETE cancels the active turn and clears buffers."""
    app, pm, _hc = _build_lifecycle_app()
    async with _runner_client(app) as client:
        await client.post(
            "/v1/sessions",
            json={
                "session_id": "553a265445caf1cdb034abe0b449485d",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        # Start a turn (don't drain — turn stays active).
        await client.post(
            "/v1/sessions/553a265445caf1cdb034abe0b449485d/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hi"}],
                "harness": "openai-agents",
            },
        )

        # Buffer a second message.
        await client.post(
            "/v1/sessions/553a265445caf1cdb034abe0b449485d/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "bye"}],
                "harness": "openai-agents",
            },
        )

        # DELETE while turn active.
        del_resp = await client.delete("/v1/sessions/553a265445caf1cdb034abe0b449485d")
        assert del_resp.status_code == 200
        assert "553a265445caf1cdb034abe0b449485d" in pm.released


@pytest.mark.asyncio
async def test_post_turn_continuation() -> None:
    """Buffered messages are drained and sent to the harness after the first turn."""
    import asyncio as _aio

    gate = _aio.Event()
    app, _pm, hc = _build_blocking_app(gate)

    async with _runner_client(app) as client:
        await client.post(
            "/v1/sessions",
            json={
                "session_id": "68d532c6117d7c15ec58a38e9c7f4790",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )

        async def _first() -> None:
            """Run and drain the first turn."""
            resp = await client.post(
                "/v1/sessions/68d532c6117d7c15ec58a38e9c7f4790/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "content": [{"type": "input_text", "text": "first"}],
                    "harness": "openai-agents",
                },
            )
            async for _ in resp.aiter_text():
                pass

        task = _aio.create_task(_first())
        await _aio.sleep(0.05)

        # Buffer a second message while the first turn is active.
        resp2 = await client.post(
            "/v1/sessions/68d532c6117d7c15ec58a38e9c7f4790/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "second"}],
                "harness": "openai-agents",
            },
        )
        assert resp2.status_code == 202

        # Unblock the first turn and wait for it to complete.
        gate.set()
        await _aio.wait_for(task, timeout=5.0)

        # Allow post-turn continuation to run (drains buffer,
        # starts background turn for the second message).
        await _aio.sleep(0.2)

    # The harness should have received both messages: the first
    # from the initial turn, the second from the continuation.
    # Each proxy_stream call posts one body to the harness.
    assert len(hc.posted_bodies) >= 2, (
        f"Expected harness to receive 2 messages (initial + "
        f"continuation), got {len(hc.posted_bodies)}"
    )


def _body_contains_text(body: dict[str, Any], needle: str) -> bool:
    """Return whether *needle* appears in any ``input_text`` block of *body*.

    The runner posts user text to the harness in two different content
    shapes: a flat list of content blocks (mid-turn injection forwards)
    and a nested list of ``message`` history items (turn-start streams).
    This walks both so a message is detected regardless of the channel
    that carried it.

    :param body: A harness request body (from ``posted_bodies`` or
        ``patched_events``).
    :param needle: Substring to search for in ``input_text`` blocks.
    :returns: ``True`` if any ``input_text`` block contains *needle*.
    """

    def _walk(node: Any) -> bool:
        if isinstance(node, dict):
            if node.get("type") == "input_text" and needle in (node.get("text") or ""):
                return True
            return any(_walk(v) for v in node.values())
        if isinstance(node, list):
            return any(_walk(v) for v in node)
        return False

    return _walk(body)


class _HandshakeHarnessClient(_ScriptedHarnessClient):
    """Blocking harness fake that emits ``injection.consumed`` for forwards.

    Simulates the real consumed-handshake (RUNNER_MESSAGE_INGEST.md
    Part B): when the runner forwards a mid-turn injection via ``post``,
    this captures the injection_id the runner stamped, and the active
    turn's stream emits a matching ``injection.consumed`` frame after the
    gate releases — exactly what the executor adapter emits on a real
    harness once it drains the injection into the running turn.
    """

    def __init__(
        self,
        gate: asyncio.Event,
        completion_gate: asyncio.Event | None = None,
        consumed_fields: dict[str, Any] | None = None,
    ) -> None:
        """Initialize with gates for consumption and optional turn completion.

        :param consumed_fields: Extra fields on each ``injection.consumed`` marker,
            e.g. ``{"delivery_unconfirmed": True}``.
        """
        super().__init__([])
        self._gate = gate
        self._consumed_ids: list[str] = []
        self._completion_gate = completion_gate
        self._consumed_fields = consumed_fields or {}

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        """Turn-1 stream: created → (gate) → consumed markers → completed."""
        del method, url, timeout
        self.posted_bodies.append(json)
        gate = self._gate
        consumed_ids = self._consumed_ids
        completion_gate = self._completion_gate
        consumed_fields = self._consumed_fields

        class _Ctx:
            status_code = 200

            async def __aenter__(self) -> Any:
                return _Handle()

            async def __aexit__(self, *_: Any) -> None:
                return None

        class _Handle:
            status_code = 200

            async def aiter_text(self) -> AsyncIterator[str]:
                yield _sse({"type": "response.created", "response": {"id": "resp_1"}})
                await gate.wait()
                # Mirror the executor adapter: once injections are consumed
                # into the running turn, echo each correlation id back.
                for inj_id in list(consumed_ids):
                    yield _sse(
                        {"type": "injection.consumed", "injection_id": inj_id, **consumed_fields}
                    )
                if completion_gate is not None:
                    await completion_gate.wait()
                yield _sse({"type": "response.completed", "response": {"id": "resp_1"}})

        return _Ctx()

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        """Record a forwarded injection + capture its injection_id."""
        del url, timeout
        self.patched_events.append(json)
        inj_id = json.get("injection_id")
        if isinstance(inj_id, str) and inj_id:
            self._consumed_ids.append(inj_id)

        class _Response:
            status_code = 200
            headers: dict[str, str] = {}
            content = b""

            def raise_for_status(self) -> None:
                pass

        return _Response()


def _build_handshake_app(
    gate: asyncio.Event,
    completion_gate: asyncio.Event | None = None,
    *,
    consumed_fields: dict[str, Any] | None = None,
    server_client: NullServerClient | None = None,
) -> tuple[FastAPI, _FakeProcessManager, _HandshakeHarnessClient]:
    """Build a runner app whose harness emits the consumed-handshake.

    :param gate: Event that unblocks the turn-1 stream (after which the
        ``injection.consumed`` markers and ``response.completed`` flow).
    :param completion_gate: Optional hold after consumption, before completion.
    :param consumed_fields: Extra fields on each ``injection.consumed`` marker.
    :param server_client: Omnigent server client fake; a silent one by default.
    :returns: ``(app, process_manager, harness_client)``.
    """
    spec = AgentSpec(spec_version=1, name="t")
    harness_client = _HandshakeHarnessClient(gate, completion_gate, consumed_fields)
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client or NullServerClient(),  # type: ignore[arg-type]
    )
    return app, pm, harness_client


class _RecordingServerClient(NullServerClient):
    """Silent Omnigent server client fake that records each POST's URL and JSON body."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.refused_notice_id: str | None = None

    async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Record the POST, then answer it like :class:`NullServerClient`."""
        body = kwargs.get("json")
        if isinstance(body, dict):
            data = body.get("data", {})
            if (
                body.get("type") == "external_conversation_item"
                and data.get("item_type") == "error"
                and self.refused_notice_id is None
            ):
                self.refused_notice_id = data["source_id"]
                httpx.Response(503, request=httpx.Request("POST", url)).raise_for_status()
            self.posts.append((url, body))
        return await super().post(url, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("unconfirmed", [True, False], ids=["unconfirmed", "confirmed"])
async def test_unconfirmed_steer_leaves_a_notice_in_the_transcript(unconfirmed: bool) -> None:
    """A steer the harness may not have taken is dropped from the buffer, so say so."""
    gate = asyncio.Event()
    server_client = _RecordingServerClient()
    app, _pm, harness = _build_handshake_app(
        gate,
        consumed_fields={"delivery_unconfirmed": unconfirmed},
        server_client=server_client,
    )
    sid = "5d0c6f0e3b6a4f1f9a2b8c7d6e5f4a3b"

    def message(text: str) -> dict[str, Any]:
        return {
            "type": "message",
            "role": "user",
            "model": "test-agent",
            "content": [{"type": "input_text", "text": text}],
            "pending_id": "pending_" + text,
            "harness": "openai-agents",
        }

    def notices() -> list[dict[str, Any]]:
        return [
            body["data"]["item_data"]
            for url, body in server_client.posts
            if url == f"/v1/sessions/{sid}/events"
            and body.get("type") == "external_conversation_item"
            and body["data"].get("item_type") == "error"
        ]

    async with _runner_client(app) as client:
        await client.post("/v1/sessions", json={"session_id": sid, "agent_id": "a" * 32})
        first = await client.post(f"/v1/sessions/{sid}/events", json=message("first"))
        assert first.status_code == 202, first.text
        await poll_until_async(lambda: sid in app.state.live_response_id, timeout_s=budget(5))
        second = await client.post(f"/v1/sessions/{sid}/events", json=message("second"))
        assert second.json()["status"] == "buffered"
        gate.set()
        await poll_until_async(
            lambda: not app.state.active_turns and not app.state.session_message_buffers.get(sid),
            timeout_s=budget(5),
        )
        if unconfirmed:
            await poll_until_async(lambda: bool(notices()), timeout_s=budget(5))

    # The steer was taken off the buffer either way, so it is never sent twice.
    assert len(harness.patched_events) == 1
    if not unconfirmed:
        assert notices() == []
        return
    [notice] = notices()
    assert server_client.refused_notice_id
    assert any(
        body.get("data", {}).get("source_id") == server_client.refused_notice_id
        for _, body in server_client.posts
    )
    assert notice["code"] == "native_steer_delivery_unconfirmed"
    assert notice["remediation"] == (
        "Check the native terminal for the message before sending it again."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("runs", [(None, None), ("A", "A"), ("A", "B"), ("A", None), (None, "A")])
@pytest.mark.parametrize("stream_response", [False, True], ids=["background", "stream"])
async def test_midturn_message_not_double_delivered_to_harness(
    monkeypatch, runs, stream_response
) -> None:
    """Live steering is consumed once and retains the initiating turn context."""
    gate = asyncio.Event()
    completion_gate = asyncio.Event()
    app, _pm, hc = _build_handshake_app(gate, completion_gate)
    sid = "ede98a0180773a70b1e81cc854ff7d8a"
    stream = hc.stream

    def record_turn(*args, **kwargs):
        logging.getLogger("omnigent.runner.test").info("steering turn dispatched")
        return stream(*args, **kwargs)

    monkeypatch.setattr(hc, "stream", record_turn)

    def headers(run):
        if run is None:
            return {}
        context = ScheduledRunLogContext(
            task_id="task-" + run,
            run_id=run,
            task_workspace_id=7,
            scheduled_at=1000,
            target="connected_host",
            session_mode="continue",
        )
        return {SCHEDULED_RUN_HEADER: context.model_dump_json()}

    def message(text):
        return {
            "type": "message",
            "role": "user",
            "model": "test-agent",
            "content": [{"type": "input_text", "text": text}],
            "pending_id": "pending_" + text,
            "harness": "openai-agents",
        }

    with capture_debug_rows("runner") as rows:
        async with _runner_client(app) as client:
            await client.post("/v1/sessions", json={"session_id": sid, "agent_id": "a" * 32})
            first = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{sid}/events",
                    json=message("first"),
                    headers=headers(runs[0]),
                    params={"stream": stream_response},
                )
            )
            try:
                if not stream_response:
                    assert (await first).status_code == 202
                # A live response proves steering is possible, beyond opening the stream.
                await poll_until_async(
                    lambda: sid in app.state.live_response_id, timeout_s=budget(5)
                )
                second = await client.post(
                    f"/v1/sessions/{sid}/events", json=message("second"), headers=headers(runs[1])
                )
                assert second.status_code == 202
                assert second.json()["status"] == "buffered"
                assert len(hc.patched_events) == 1
                gate.set()
                await poll_until_async(
                    lambda: not app.state.session_message_buffers.get(sid), timeout_s=budget(5)
                )
                assert _body_contains_text(hc.patched_events[0], "second")
                # Consumed and queued inputs both retain their IDs until delivery completes.
                assert app.state.active_turns
                repeated = await client.post(
                    f"/v1/sessions/{sid}/events", json=message("second"), headers=headers(runs[1])
                )
                assert repeated.status_code == 202
                assert repeated.json()["status"] == "duplicate"
            finally:
                gate.set()
                completion_gate.set()
                response = await asyncio.wait_for(first, timeout=budget(5))
            assert response.status_code == (200 if stream_response else 202)
            await poll_until_async(
                lambda: (
                    not app.state.active_turns and not app.state.session_message_buffers.get(sid)
                ),
                timeout_s=budget(5),
            )
    assert len(hc.posted_bodies) == 1
    assert len(hc.patched_events) == 1
    assert _body_contains_text(hc.patched_events[0], "second")
    probes = [row for row in rows if row["message"] == "steering turn dispatched"]
    expected = [runs[0]]
    assert [row["attributes"].get("run_id") for row in probes] == expected
    assert [row["attributes"].get("task_id") for row in probes] == [
        "task-" + run if run else None for run in expected
    ]
    assert all(row["session_id"] == sid for row in probes)


class _RefusingSteerHarnessClient(_HandshakeHarnessClient):
    """Harness fake whose turn ended before the runner's steer forward landed.

    Mirrors the scaffold: a steer (``injection_id`` set) with no live turn to
    inject into is refused with 409, so the runner keeps it buffered.
    """

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        """Record the forwarded steer and refuse it."""
        del url, timeout
        self.patched_events.append(json)

        class _Response:
            status_code = 409
            headers: dict[str, str] = {}
            content = b'{"error": "no active turn to inject into"}'
            text = content.decode()

        return _Response()


@pytest.mark.asyncio
async def test_refused_steer_is_delivered_as_fresh_continuation_turn() -> None:
    """A steer the harness refused is not lost: it runs as the continuation turn.

    The harness refuses a steer whose turn already ended, so the buffered copy
    is the only delivery. The continuation body must not carry the steer's
    ``injection_id``, or the harness would refuse to start that turn too.
    """
    gate = asyncio.Event()
    spec = AgentSpec(spec_version=1, name="t")
    hc = _RefusingSteerHarnessClient(gate)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    sid = "5c0b6f1e2d3a4b5c6d7e8f9a0b1c2d3e"
    message = {
        "type": "message",
        "role": "user",
        "model": "test-agent",
        "harness": "openai-agents",
    }
    async with _runner_client(app) as client:
        await client.post("/v1/sessions", json={"session_id": sid, "agent_id": "a" * 32})
        first = {**message, "content": [{"type": "input_text", "text": "first"}]}
        assert (await client.post(f"/v1/sessions/{sid}/events", json=first)).status_code == 202
        await asyncio.sleep(0.05)
        second = {**message, "content": [{"type": "input_text", "text": "second"}]}
        resp2 = await client.post(f"/v1/sessions/{sid}/events", json=second)
        assert resp2.json()["status"] == "buffered"
        gate.set()
        for _ in range(200):
            if len(hc.posted_bodies) >= 2:
                break
            await asyncio.sleep(0.01)

    assert len(hc.patched_events) == 1
    assert hc.patched_events[0].get("injection_id"), "the steer forward carries its id"
    assert len(hc.posted_bodies) == 2, f"expected a continuation turn: {hc.posted_bodies}"
    continuation = hc.posted_bodies[1]
    assert _body_contains_text(continuation, "second")
    assert "injection_id" not in continuation, continuation


@pytest.mark.asyncio
async def test_native_buffered_messages_each_delivered_once_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claude-native: every buffered message is delivered once, in order.

    Repro for the observed ``1 2 4 4 5 6 7 8 9 0`` corruption. claude-native
    turns are instant and ``run_turn`` types only the *latest* user message,
    so the runner's LLM-oriented machinery mis-delivers for native sessions:
    the collapse-batch continuation (``next_body = all_bodies[-1]``) types
    only the last buffered message (dropping the rest), and the mid-turn
    forward races the instant turn's teardown (duplicating).

    The native path (RUNNER_MESSAGE_INGEST.md Part C) instead skips the
    forward and drains the buffer ONE message at a time, so each buffered
    message gets its own continuation turn — typed exactly once, in order.

    This test buffers 2, 3, 4 behind a blocked first turn and asserts:
    (a) no mid-turn forward POSTs happen (native skips them), and
    (b) the continuation starts a turn per buffered message carrying 2, 3,
    4 as the latest user text, in order — not a single collapsed "4" turn.
    """
    import asyncio as _aio

    def _skip_tools_changed_notification(*args: object, **kwargs: object) -> None:
        """
        Skip MCP tools/list notification in this fake native harness test.

        :param args: Positional notification arguments.
        :param kwargs: Keyword notification arguments.
        :returns: None.
        """
        del args, kwargs

    monkeypatch.setattr(
        claude_native_bridge,
        "post_tools_changed",
        _skip_tools_changed_notification,
    )

    gate = _aio.Event()
    app, _pm, hc = _build_native_app(gate)

    async def _post(text: str) -> httpx.Response:
        """POST one user message carrying an agent_id (drives spec resolve)."""
        return await client.post(
            "/v1/sessions/11b4a5755857531509b492c3f9a7a1a6/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "agent_id": "0c5de81a62eeb73d54466214cf37e5db",
                "content": [{"type": "input_text", "text": text}],
            },
        )

    async with _runner_client(app) as client:
        # Message "1" starts turn 0; its _run_turn_bg resolves + caches the
        # claude-native spec (before streaming), then blocks on the gate.
        assert (await _post("1")).status_code == 202
        # Wait until turn 0 has streamed (spec is cached → native detected)
        # and is now blocked on the gate, i.e. provably active.
        for _ in range(200):
            if hc.posted_bodies:
                break
            await _aio.sleep(0.01)

        # 2, 3, 4 arrive while turn 0 is active → buffered (native: no forward).
        for text in ("2", "3", "4"):
            resp = await _post(text)
            assert resp.status_code == 202, f"{text!r}: {resp.status_code} {resp.text}"
            assert resp.json()["status"] == "buffered"

        # Release turn 0; the buffer drains one-at-a-time. Each continuation
        # turn completes immediately, re-entering the drain for the next.
        gate.set()
        for _ in range(300):
            if len(hc.posted_bodies) >= 4:
                break
            await _aio.sleep(0.01)

    # (a) No mid-turn forward for a native session — the forward is the
    # unreliable injection race we removed for native harnesses.
    assert hc.patched_events == [], (
        f"native sessions must not forward mid-turn injections; got {hc.patched_events}"
    )
    # (b) One continuation turn per buffered message, each typing 2, 3, 4
    # as its latest user text, in order (snapshotted at stream time — see
    # turn_latest_texts). Collapse (the bug) would yield a single
    # continuation whose latest text is "4", dropping 2 and 3.
    continuation_latest = hc.turn_latest_texts[1:]
    assert continuation_latest == ["2", "3", "4"], (
        f"expected one continuation turn per buffered message delivering "
        f"2, 3, 4 in order; got {continuation_latest}. A collapsed ['4'] "
        f"means intermediate messages were dropped from the terminal.\n"
        f"turn_latest_texts={hc.turn_latest_texts}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["pending", "stable_id", "input_stable_id"])
async def test_repeated_forward_of_a_queued_or_running_message_is_dropped(
    monkeypatch: pytest.MonkeyPatch, identity: str, db_uri: str, tmp_path: Path
) -> None:
    """Native mirroring must not let a lost-ack retry restart an accepted input."""
    async with contextlib.AsyncExitStack() as clients:
        monkeypatch.setattr(claude_native_bridge, "post_tools_changed", lambda *_a, **_k: None)
        gate = asyncio.Event()
        app, _pm, harness = _build_native_app(gate)
        running_id = "pending_" + "a" * 32
        queued_id = "pending_" + "b" * 32

        session_id = "11b4a5755857531509b492c3f9a7a1a6"
        server_client = None
        if identity != "pending":
            from omnigent.runtime import pending_inputs
            from omnigent.runtime.agent_cache import AgentCache
            from omnigent.server.app import create_app
            from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
            from omnigent.stores.artifact_store.local import LocalArtifactStore
            from omnigent.stores.conversation_store.sqlalchemy_store import (
                SqlAlchemyConversationStore,
            )
            from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
            from tests.server.helpers import create_test_agent

            artifacts = LocalArtifactStore(str(tmp_path / "mirror-artifacts"))
            server = create_app(
                agent_store=SqlAlchemyAgentStore(db_uri),
                file_store=SqlAlchemyFileStore(db_uri),
                conversation_store=SqlAlchemyConversationStore(db_uri),
                artifact_store=artifacts,
                agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
            )
            server_client = await clients.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server), base_url="http://server"
                )
            )
            agent = await create_test_agent(server_client)
            created = await server_client.post("/v1/sessions", json={"agent_id": agent["id"]})
            assert created.status_code == 201, created.text
            session_id = created.json()["id"]
            running_id, queued_id = [
                pending_inputs.record(
                    session_id, [{"type": "input_text", "text": text}], stable_id=token * 32
                )
                for text, token in [("1", "a"), ("2", "b")]
            ]

        async def post(client: httpx.AsyncClient, text: str, pending_id: str) -> str:
            response = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "agent_id": "0c5de81a62eeb73d54466214cf37e5db",
                    "content": [{"type": "input_text", "text": text}],
                    "pending_id": pending_id,
                    **(
                        {identity: ("a" if text == "1" else "b") * 32}
                        if identity != "pending"
                        else {}
                    ),
                },
            )
            assert response.status_code == 202, response.text
            return response.json()["status"]

        def settled(turns: int) -> bool:
            return len(harness.turn_latest_texts) == turns and not app.state.active_turns

        async with _runner_client(app) as client:
            assert await post(client, "1", running_id) == "accepted"
            await poll_until_async(lambda: bool(harness.posted_bodies), timeout_s=budget(5))
            assert await post(client, "1", running_id) == "duplicate"
            assert await post(client, "2", queued_id) == "buffered"
            assert await post(client, "2", queued_id) == "duplicate"

            gate.set()
            await poll_until_async(lambda: settled(2), timeout_s=budget(5))
            assert harness.turn_latest_texts == ["1", "2"]

            if server_client is not None:
                # The real transcript route persists both echoes and releases pending input IDs.
                for text in ["1", "2"]:
                    mirrored = await server_client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            "type": "external_conversation_item",
                            "data": {
                                "item_type": "message",
                                "item_data": {
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": text}],
                                },
                                "response_id": "native-transcript",
                                "source_id": f"native-transcript:{text}",
                            },
                        },
                    )
                    assert mirrored.status_code == 202, mirrored.text
                assert not pending_inputs.snapshot_for(session_id)
                assert await post(client, "1", running_id) == "duplicate"
                assert harness.turn_latest_texts == ["1", "2"]
            else:
                # Legacy pending-only identities still expire at turn end.
                assert await post(client, "1", running_id) == "accepted"
                await poll_until_async(lambda: settled(3), timeout_s=budget(5))
                assert harness.turn_latest_texts == ["1", "2", "1"]


@pytest.mark.asyncio
async def test_repeated_forward_of_each_coalesced_message_is_dropped() -> None:
    """All messages drained into one SDK turn remain owned until it finishes."""
    first_gate = asyncio.Event()
    coalesced_gate = asyncio.Event()
    app, _pm, harness = _build_blocking_app(first_gate)
    session_id = "2bb972bd50434200b2f543b79a581086"

    async def post(client: httpx.AsyncClient, text: str) -> str:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "agent_id": "0c5de81a62eeb73d54466214cf37e5db",
                "content": [{"type": "input_text", "text": text}],
                "pending_id": f"pending_{text}",
                "harness": "openai-agents",
            },
        )
        assert response.status_code == 202, response.text
        return response.json()["status"]

    async with _runner_client(app) as client:
        assert await post(client, "first") == "accepted"
        await poll_until_async(lambda: len(harness.posted_bodies) == 1, timeout_s=budget(5))
        assert await post(client, "second") == "buffered"
        assert await post(client, "third") == "buffered"
        # The first stream already captured first_gate; hold its continuation separately.
        harness._gate = coalesced_gate
        first_gate.set()
        await poll_until_async(lambda: len(harness.posted_bodies) == 2, timeout_s=budget(5))
        assert _body_contains_text(harness.posted_bodies[1], "second")
        assert _body_contains_text(harness.posted_bodies[1], "third")
        assert await post(client, "second") == "duplicate"
        assert await post(client, "third") == "duplicate"
        coalesced_gate.set()
        await poll_until_async(lambda: not app.state.active_turns, timeout_s=budget(5))
        assert len(harness.posted_bodies) == 2
        assert await post(client, "second") == "accepted"
        await poll_until_async(
            lambda: len(harness.posted_bodies) == 3 and not app.state.active_turns,
            timeout_s=budget(5),
        )


class _GatedFileServerClient:
    """Server client that parks the gated file fetch until released.

    ``_resolve_forwarded_message_content`` awaits two GETs per
    ``file_id`` block (metadata, then content). Blocking the metadata
    GET parks the message that carries that block *inside* content
    resolution — before it reaches ``post_session_events``' turn-vs-buffer
    gate — so a later, plain-text message can claim the turn first. This
    is the deterministic trigger for the runner's arrival-order vs
    resolution-order defect.
    """

    def __init__(self) -> None:
        """Initialize the gate events and the call log."""
        self.meta_fetch_started = asyncio.Event()
        self.release = asyncio.Event()
        self.get_calls: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> Any:
        """Return a file response; park on the gated file's metadata GET."""
        del kwargs
        self.get_calls.append(url)
        if url.endswith("/content"):
            return _GatedFileServerClient._Resp(body=b"png-bytes")
        # Metadata GET for the gated file: signal that the caller is now
        # parked inside resolution, then block until the test releases it.
        self.meta_fetch_started.set()
        await self.release.wait()
        return _GatedFileServerClient._Resp(
            payload={
                "id": "c531a3c97ad5fca15709d73d1f734a0c",
                "filename": "a.png",
                "content_type": "image/png",
            }
        )

    class _Resp:
        """Minimal httpx-Response stand-in for file metadata/content."""

        def __init__(self, *, body: bytes = b"", payload: dict[str, Any] | None = None) -> None:
            """Hold either raw bytes (content) or a metadata payload."""
            self.content = body
            self._payload = payload or {}
            self.headers = {"content-type": self._payload.get("content_type", "image/png")}
            self.status_code = 200

        def json(self) -> dict[str, Any]:
            """Return the metadata payload."""
            return self._payload

        def raise_for_status(self) -> None:
            """No-op: the gated client never returns error statuses."""
            return


@pytest.mark.asyncio
async def test_messages_reach_harness_in_submission_order() -> None:
    """Two messages must reach the harness in the order they were sent.

    Repro for the web→TUI / claude-native out-of-order symptom. In
    ``post_session_events`` (omnigent/runner/app.py) the turn-vs-buffer
    decision (the ``if conversation_id in _active_turns`` check at ~4237)
    runs *after* ``await _resolve_forwarded_message_content`` (~4230).
    A message with slow content resolution (e.g. a remote runner inlining
    an uploaded image) is therefore parked before it can claim the turn,
    letting a later plain-text message overtake it and start the first
    turn. The runner orders turns by resolution-completion, not arrival.

    The test makes this deterministic: "alpha-first" (submitted first,
    carries a gated image) is held inside resolution while "bravo-second"
    (submitted second, plain text) races ahead. The invariant under test
    is that the FIRST turn the harness sees carries the FIRST-submitted
    message.
    """
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    pm = _FakeProcessManager(hc)
    server = _GatedFileServerClient()
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server,  # type: ignore[arg-type]
    )

    # NB: post events directly (first event auto-creates session state),
    # mirroring test_sessions_native_resolves_file_id_before_harness. An
    # explicit POST /v1/sessions needs a spec_resolver this app omits.
    async with _runner_client(app) as client:

        async def _post_alpha() -> httpx.Response:
            """POST the first message (gated image + text)."""
            return await client.post(
                "/v1/sessions/ea532aed7642ec833ab31a5649c3495b/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "content": [
                        {
                            "type": "input_image",
                            "file_id": "c531a3c97ad5fca15709d73d1f734a0c",
                            "filename": "a.png",
                        },
                        {"type": "input_text", "text": "alpha-first"},
                    ],
                    "harness": "openai-agents",
                },
            )

        # Submit alpha first; it takes arrival slot 0, passes the ingest
        # gate, and parks inside content resolution on the gated metadata
        # fetch — holding its slot open.
        alpha_task = asyncio.create_task(_post_alpha())
        await asyncio.wait_for(server.meta_fetch_started.wait(), timeout=5.0)

        # Submit bravo second, as a task: under the ordering fix it cannot
        # return until alpha's decision completes, so awaiting it inline
        # here would deadlock. Bravo takes arrival slot 1 and blocks at the
        # ingest gate behind alpha even though its plain-text content
        # resolves instantly.
        async def _post_bravo() -> httpx.Response:
            """POST the second message (plain text)."""
            return await client.post(
                "/v1/sessions/ea532aed7642ec833ab31a5649c3495b/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "content": [{"type": "input_text", "text": "bravo-second"}],
                    "harness": "openai-agents",
                },
            )

        bravo_task = asyncio.create_task(_post_bravo())
        # Let bravo reach its steady state: blocked at the gate (fixed) or
        # already racing into the turn-vs-buffer decision (buggy). This is
        # what makes the assertion below catch a regression — without the
        # gate, bravo's plain-text turn starts here while alpha is parked.
        await asyncio.sleep(0.05)

        # Release alpha; correct ordering requires alpha's decision (start
        # turn) to complete before bravo's (buffer behind the active turn).
        server.release.set()
        alpha_resp = await asyncio.wait_for(alpha_task, timeout=5.0)
        bravo_resp = await asyncio.wait_for(bravo_task, timeout=5.0)
        assert alpha_resp.status_code == 202
        assert bravo_resp.status_code == 202

        # Wait for the first turn to reach the harness.
        for _ in range(200):
            if hc.posted_bodies:
                break
            await asyncio.sleep(0.01)

    assert hc.posted_bodies, "harness never received a turn"
    # The harness builds each turn from session history, so the order of
    # user messages there reflects the order the runner accepted them.
    # Submission order was alpha → bravo, so "alpha-first" must precede
    # "bravo-second". They are reversed today: "bravo-second" reached the
    # runner's turn gate first (alpha was still parked in content
    # resolution) and so was appended to history first. Containment alone
    # is not enough to assert here — both texts are present — only order
    # distinguishes the bug.
    ordered = _ordered_user_texts(hc.posted_bodies[0])
    assert ordered.index("alpha-first") < ordered.index("bravo-second"), (
        "out-of-order delivery: 'alpha-first' was submitted before "
        "'bravo-second', but the harness sees them in the order "
        f"{ordered}. post_session_events gates turn-vs-buffer AFTER "
        "awaiting content resolution, so a message with slow resolution is "
        "overtaken by a later one."
    )


@pytest.mark.asyncio
async def test_forwarded_model_override_reaches_the_harness() -> None:
    """A routed model rides the forwarded message all the way to the harness.

    Intelligent routing puts its pick in-band on the native-terminal message
    (``model_override``); the harness forwards it into
    ``CreateResponseRequest.model_override`` and the executor adapter into
    ``ExecutorConfig.model``, which is the only way a native TUI learns to
    type ``/model`` for this turn. ``_run_turn_bg`` builds the harness body
    field by field, so a missing thread-through silently drops the switch —
    the routing card claims a model was applied while the pane never moves.
    """
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    pm = _FakeProcessManager(hc)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/dd0f1b1a7e3f4a6c8f2b5c9d0e1f2a3b/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hi"}],
                "harness": "claude-native",
                "model_override": "databricks-claude-sonnet-5",
            },
        )
        assert resp.status_code == 202
        for _ in range(200):
            if hc.posted_bodies:
                break
            await asyncio.sleep(0.01)

    assert hc.posted_bodies, "harness never received a turn"
    assert hc.posted_bodies[0].get("model_override") == "databricks-claude-sonnet-5", (
        "the routed model was dropped between the runner's message intake and "
        f"the harness body: {hc.posted_bodies[0].keys()}"
    )


@pytest.mark.asyncio
async def test_forwarded_reasoning_effort_reaches_the_harness() -> None:
    """The turn's reasoning effort rides the forwarded message to the harness.

    ``_run_turn_bg`` builds the harness body field by field, so an effort that
    is not threaded never becomes ``ExecutorConfig.extra["reasoning_effort"]``
    and in-process harnesses (pi among them) run at the model default while the
    session row claims otherwise — the background-turn half of #3536. The
    server-side half (sending the persisted effort per event) stays with that
    issue; here an in-band value and a prior ``effort_change`` are threaded.
    """
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    pm = _FakeProcessManager(hc)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session = "ee1f2b3c4d5e6f708192a3b4c5d6e7f8"

    async with _runner_client(app) as client:
        resp = await client.post(
            f"/v1/sessions/{session}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hi"}],
                "harness": "pi",
                "reasoning": {"effort": "high"},
            },
        )
        assert resp.status_code == 202
        for _ in range(200):
            if hc.posted_bodies:
                break
            await asyncio.sleep(0.01)

        assert hc.posted_bodies, "harness never received a turn"
        assert hc.posted_bodies[0].get("reasoning") == {"effort": "high"}, (
            "the effort was dropped between the runner's message intake and the "
            f"harness body: {hc.posted_bodies[0].keys()}"
        )

        # A mid-session /effort change is remembered, so the next turn carries
        # it without the client repeating it in-band.
        effort_resp = await client.post(
            f"/v1/sessions/{session}/events",
            json={"type": "effort_change", "effort": "low"},
        )
        assert effort_resp.status_code == 204
        hc.posted_bodies.clear()
        resp = await client.post(
            f"/v1/sessions/{session}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "again"}],
                "harness": "pi",
            },
        )
        assert resp.status_code == 202
        for _ in range(200):
            if hc.posted_bodies:
                break
            await asyncio.sleep(0.01)

    assert hc.posted_bodies, "harness never received the second turn"
    assert hc.posted_bodies[0].get("reasoning") == {"effort": "low"}


@pytest.mark.asyncio
async def test_forwarded_reasoning_effort_keeps_codex_native_full_ladder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A codex-native turn keeps Sol's ``ultra``; the SDK codex cap must not filter it.

    The runner filters the turn's effort through the declared effort family of
    the harness the session's spec resolves to. codex-native used to share the
    SDK codex family (capped at ``xhigh``), so a session created or forked at
    ``ultra`` had its effort dropped here and Codex ran its default.
    """
    # A native turn also nudges the tool relay, which waits 30s for a bridge
    # server-info file no fake harness ever writes.
    monkeypatch.setattr(
        claude_native_bridge, "post_tools_changed", lambda _bridge_dir, **kwargs: None
    )
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    pm = _FakeProcessManager(hc)
    spec = AgentSpec(spec_version=1, name="t", executor=ExecutorSpec(type="codex-native"))

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session = "ee1f2b3c4d5e6f708192a3b4c5d6e7f9"

    async with _runner_client(app) as client:
        resp = await client.post(
            f"/v1/sessions/{session}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "agent",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hi"}],
                "harness": "codex-native",
                "reasoning": {"effort": "ultra"},
            },
        )
        assert resp.status_code == 202
        for _ in range(200):
            if hc.posted_bodies:
                break
            await asyncio.sleep(0.01)

    assert hc.posted_bodies, "harness never received a turn"
    assert hc.posted_bodies[0].get("reasoning") == {"effort": "ultra"}


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback_on_refusal", [False, True])
async def test_refused_codex_startup_effort_follows_the_server_rollback_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    rollback_on_refusal: bool,
) -> None:
    """An older server keeps a refused startup effort for the next turn; a newer one rolls back."""
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge

    monkeypatch.setattr(
        claude_native_bridge, "post_tools_changed", lambda _bridge_dir, **kwargs: None
    )
    # No published bridge, so the live update is refused as it is while Codex starts.
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )
    spec = AgentSpec(spec_version=1, name="t", executor=ExecutorSpec(type="codex-native"))

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session = "ee1f2b3c4d5e6f708192a3b4c5d6e7fa"
    message = {
        "type": "message",
        "role": "user",
        "agent_id": "agent",
        "model": "test-agent",
        "content": [{"type": "input_text", "text": "hi"}],
        "harness": "codex-native",
    }
    effort_change: dict[str, Any] = {"type": "effort_change", "effort": "high"}
    if rollback_on_refusal:
        effort_change["rollback_on_refusal"] = True

    async with _runner_client(app) as client:
        for turn in (1, 2):
            if turn == 2:
                refused = await client.post(f"/v1/sessions/{session}/events", json=effort_change)
                assert refused.status_code == 503, refused.text
                assert refused.json().get("rollback_on_refusal") is (
                    True if rollback_on_refusal else None
                )
                hc.posted_bodies.clear()
            resp = await client.post(f"/v1/sessions/{session}/events", json=message)
            assert resp.status_code == 202
            for _ in range(200):
                if hc.posted_bodies:
                    break
                await asyncio.sleep(0.01)
            assert hc.posted_bodies, f"harness never received turn {turn}"

    expected = None if rollback_on_refusal else {"effort": "high"}
    assert hc.posted_bodies[0].get("reasoning") == expected


@pytest.mark.asyncio
async def test_buffered_continuation_skips_transient_idle() -> None:
    """End-of-turn `idle` is suppressed when a buffered message will start a new turn."""
    import asyncio as _aio

    gate = _aio.Event()
    app, _pm, _hc = _build_blocking_app(gate)

    async with _runner_client(app) as client:
        await client.post(
            "/v1/sessions",
            json={
                "session_id": "daec53e4bab215026ded66b565924480",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )

        collected: list[dict[str, Any]] = []

        async def _sub() -> None:
            async with client.stream(
                "GET", "/v1/sessions/daec53e4bab215026ded66b565924480/stream"
            ) as stream:
                async for line in stream.aiter_lines():
                    if line.startswith("data: "):
                        payload = line[6:]
                        if payload == "[DONE]":
                            return
                        collected.append(json.loads(payload))

        sub_task = _aio.create_task(_sub())
        await _aio.sleep(0.05)

        async def _first() -> None:
            resp = await client.post(
                "/v1/sessions/daec53e4bab215026ded66b565924480/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "content": [{"type": "input_text", "text": "first"}],
                    "harness": "openai-agents",
                },
            )
            async for _ in resp.aiter_text():
                pass

        turn_task = _aio.create_task(_first())
        await _aio.sleep(0.05)

        await client.post(
            "/v1/sessions/daec53e4bab215026ded66b565924480/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "second"}],
                "harness": "openai-agents",
            },
        )

        gate.set()
        await _aio.wait_for(turn_task, timeout=5.0)
        await _aio.sleep(0.3)

        await client.delete("/v1/sessions/daec53e4bab215026ded66b565924480")
        await _aio.wait_for(sub_task, timeout=5.0)

    statuses = [e["status"] for e in collected if e.get("type") == "session.status"]
    # Buffered continuation: the turn-1 idle must be skipped so the client
    # never sees a running → idle → running flicker that would hide the
    # Working indicator. Expected: running (turn 1), running (turn 2),
    # then a terminal idle once the buffer drains.
    assert "idle" not in statuses[:-1], (
        f"Expected no transient idle between turns; got statuses: {statuses}"
    )


@pytest.mark.asyncio
async def test_cancelled_turn_publishes_idle_so_client_unsticks() -> None:
    """CancelledError in `_drain_streaming_response` must publish idle.

    Without this, the client sits on stale ``running`` forever after DELETE.
    """
    import asyncio as _aio

    gate = _aio.Event()  # never set → harness stream blocks forever
    app, _pm, _hc = _build_blocking_app(gate)

    async with _runner_client(app) as client:
        await client.post(
            "/v1/sessions",
            json={
                "session_id": "1a6237b81972b420cfd54818b51d1e21",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )

        collected: list[dict[str, Any]] = []

        async def _sub() -> None:
            async with client.stream(
                "GET", "/v1/sessions/1a6237b81972b420cfd54818b51d1e21/stream"
            ) as stream:
                async for line in stream.aiter_lines():
                    if line.startswith("data: "):
                        payload = line[6:]
                        if payload == "[DONE]":
                            return
                        collected.append(json.loads(payload))

        sub_task = _aio.create_task(_sub())
        await _aio.sleep(0.05)

        async def _stuck() -> None:
            resp = await client.post(
                "/v1/sessions/1a6237b81972b420cfd54818b51d1e21/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "test-agent",
                    "content": [{"type": "input_text", "text": "blocked"}],
                    "harness": "openai-agents",
                },
            )
            async for _ in resp.aiter_text():
                pass

        turn_task = _aio.create_task(_stuck())
        await _aio.sleep(0.1)

        # DELETE cancels the turn task — exercises `_drain_streaming_response`'s
        # CancelledError path.
        del_resp = await client.delete("/v1/sessions/1a6237b81972b420cfd54818b51d1e21")
        assert del_resp.status_code == 200

        gate.set()  # unblock the stuck stream so the test can finish
        with contextlib.suppress(Exception):
            await _aio.wait_for(turn_task, timeout=2.0)
        await _aio.wait_for(sub_task, timeout=2.0)

    statuses = [e["status"] for e in collected if e.get("type") == "session.status"]
    # Without the fix, the only emitted status is "running" — client stays stuck.
    assert "idle" in statuses, f"Cancelled turn must publish a terminal status; got: {statuses}"


class _FakeServerClient:
    """Fake server_client that returns paginated history items.

    Items must have an ``"id"`` field. Supports ``order``, ``after`` cursor
    and ``limit`` params, returns ``has_more`` when more pages
    exist. Tracks GET calls for assertion.
    """

    def __init__(
        self, items: list[dict[str, Any]], *, session_snapshot: dict[str, Any] | None = None
    ) -> None:
        self._items = items
        self._session_snapshot: dict[str, Any] = session_snapshot or {}
        self.get_calls: list[dict[str, str]] = []

    async def get(
        self, url: str, *, params: dict[str, str] | None = None, timeout: float = 10.0
    ) -> Any:
        del timeout
        params = params or {}
        self.get_calls.append(dict(params))

        # Session snapshot GET (e.g. /v1/sessions/{id}, no /items suffix).
        if "/items" not in url:
            snapshot = dict(self._session_snapshot)

            class _SnapshotResp:
                status_code = 200

                def json(self) -> dict[str, Any]:
                    return snapshot

            return _SnapshotResp()

        after = params.get("after")
        limit = int(params.get("limit", "100"))
        items = self._items if params.get("order", "asc") == "asc" else self._items[::-1]

        # Find start index based on after cursor.
        start = 0
        if after:
            for i, item in enumerate(items):
                if item.get("id") == after:
                    start = i + 1
                    break
        page = items[start : start + limit]
        has_more = (start + limit) < len(items)

        class _Resp:
            status_code = 200

            def json(self) -> dict[str, Any]:
                return {"data": page, "has_more": has_more}

        return _Resp()


def _build_history_helpers(
    server_client: _FakeServerClient | httpx.AsyncClient,
    last_server_item_id: dict[str, str],
) -> SessionHistory:
    async def unexpected_persist(_session_id: str, _items: list[dict[str, Any]]) -> None:
        raise AssertionError("Loading history must not persist items")

    return build_session_history(
        _background_tasks=set(),
        _last_server_item_id=last_server_item_id,
        _persist_cancellation_items=unexpected_persist,
        _session_histories={},
        _session_spec_cache={},
        server_client=cast(httpx.AsyncClient, server_client),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_kind", ["summary", "snapshot", "empty-snapshot", "no-summary"])
@pytest.mark.parametrize(
    ("compaction_indices", "drop_index"),
    [
        ((), None),
        ((), 349),
        ((), 999),
        ((0,), None),
        ((349,), None),
        ((250,), None),
        ((249,), None),
        ((150,), None),
        ((149,), None),
        ((149,), 250),
        ((49,), None),
        ((10, 149, 250), None),
        ((300, 340), None),
        ((149, 349), 349),
        ((249, 250), 250),
        ((250,), 250),
        ((250,), 349),
        ((250,), 0),
    ],
)
async def test_history_load_prunes_to_latest_retained_compaction(
    snapshot_kind: str,
    compaction_indices: tuple[int, ...],
    drop_index: int | None,
) -> None:
    history: list[dict[str, Any]] = [
        {
            "id": f"item_{index}",
            "type": "message",
            "role": "user" if index % 2 == 0 else "assistant",
            "content": [{"type": "input_text", "text": f"message {index}"}],
        }
        for index in range(350)
    ]
    snapshot = [{"type": "message", "role": "assistant", "content": "snapshot context"}]
    for index in compaction_indices:
        history[index] = {
            "id": f"item_{index}",
            "type": "compaction",
        }
        if snapshot_kind != "no-summary":
            history[index]["summary"] = f"summary {index}"
        if snapshot_kind in ("snapshot", "empty-snapshot"):
            history[index]["compacted_messages"] = snapshot if snapshot_kind == "snapshot" else []

    latest_compaction = max(
        (index for index in compaction_indices if index != drop_index), default=-1
    )
    expected = [
        item
        for index, item in enumerate(history)
        if index > latest_compaction and index != drop_index
    ]
    if latest_compaction >= 0:
        if snapshot_kind == "snapshot":
            expected = snapshot + expected
        else:
            summary = "" if snapshot_kind == "no-summary" else f"summary {latest_compaction}"
            expected = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": COMPACTION_SUMMARY_REPLAY_PROMPT}],
                },
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": summary}],
                },
                *expected,
            ]

    server_client = _FakeServerClient(history)
    last_server_item_id = {"history": "previous_anchor"}
    helpers = _build_history_helpers(server_client, last_server_item_id)
    loaded = await helpers.load_history_as_input(
        "history", drop_item_id=f"item_{drop_index}" if drop_index is not None else None
    )

    assert loaded == expected
    assert last_server_item_id == {"history": "item_349"}
    page_count = (349 - latest_compaction) // 100 + 1 if latest_compaction >= 0 else 4
    assert server_client.get_calls == [
        {
            "limit": "100",
            "order": "desc",
            **({"after": f"item_{350 - 100 * page_index}"} if page_index else {}),
        }
        for page_index in range(page_count)
    ]


@pytest.mark.asyncio
async def test_history_load_stops_reading_older_pages_at_compaction() -> None:
    class TrackedItem(dict[str, Any]):
        pass

    seen_items: list[weakref.ReferenceType[TrackedItem]] = []
    live_item_counts: list[int] = []
    history: list[dict[str, Any]] = [
        {
            "id": f"item_{index}",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": str(index)}],
        }
        for index in range(1000)
    ]
    for index in range(99, 900, 100):
        history[index] = {
            "id": f"item_{index}",
            "type": "compaction",
            "summary": f"summary {index}",
        }

    class CopyingServerClient(_FakeServerClient):
        """Track decoded item lifetimes separately from the server's source items."""

        async def get(
            self, url: str, *, params: dict[str, str] | None = None, timeout: float = 10.0
        ) -> Any:
            response = await super().get(url, params=params, timeout=timeout)
            payload = response.json()
            decoded = [TrackedItem(item) for item in payload["data"]]
            seen_items.extend(weakref.ref(item) for item in decoded)
            live_item_counts.append(sum(reference() is not None for reference in seen_items))
            response.json = lambda: {**payload, "data": decoded}
            return response

    server_client = CopyingServerClient(history)
    last_server_item_id: dict[str, str] = {}
    helpers = _build_history_helpers(server_client, last_server_item_id)

    assert await helpers.load_history_as_input("history") == helpers.convert_raw_items_to_input(
        history
    )
    assert last_server_item_id == {"history": "item_999"}
    assert len(server_client.get_calls) == 2
    assert len(seen_items) == 200
    assert max(live_item_counts) <= 200


@pytest.mark.asyncio
async def test_history_load_empty_preserves_existing_anchor() -> None:
    server_client = _FakeServerClient([])
    last_server_item_id = {"history": "previous_anchor"}
    helpers = _build_history_helpers(server_client, last_server_item_id)

    assert await helpers.load_history_as_input("history") == []
    assert last_server_item_id == {"history": "previous_anchor"}
    assert server_client.get_calls == [{"limit": "100", "order": "desc"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [404, 503, "connection"])
@pytest.mark.parametrize("failure_page", [1, 2, 3])
@pytest.mark.parametrize("compacted", [False, True])
async def test_history_load_http_failure_keeps_chronological_prefix(
    failure: int | str,
    failure_page: int,
    compacted: bool,
) -> None:
    history = [
        {
            "id": f"item_{index}",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": str(index)}],
        }
        for index in range(250)
    ]
    if compacted:
        for index in (50, 150):
            history[index] = {
                "id": f"item_{index}",
                "type": "compaction",
                "summary": f"summary {index}",
            }

    class FailingServerClient(_FakeServerClient):
        async def get(
            self, url: str, *, params: dict[str, str] | None = None, timeout: float = 10.0
        ) -> Any:
            assert params is not None
            page_number = 1 + sum(call["order"] == params["order"] for call in self.get_calls)
            if page_number == failure_page:
                self.get_calls.append(dict(params))
                if failure == "connection":
                    raise httpx.ConnectError("history endpoint unavailable")
                return httpx.Response(cast(int, failure))
            return await super().get(url, params=params, timeout=timeout)

    server_client = FailingServerClient(history)
    last_server_item_id = {"history": "previous_anchor"}
    helpers = _build_history_helpers(server_client, last_server_item_id)
    complete = compacted and failure_page == 3
    expected_count = len(history) if complete else (failure_page - 1) * 100
    expected = helpers.convert_raw_items_to_input(
        [item for item in history[:expected_count] if item["id"] != "item_150"]
    )

    assert await helpers.load_history_as_input("history", drop_item_id="item_150") == expected
    assert last_server_item_id == {
        "history": f"item_{expected_count - 1}" if expected_count else "previous_anchor"
    }
    # A retained compaction on page two makes a later failing page irrelevant.
    page_count = min(failure_page, 2) if compacted else failure_page
    expected_calls = [
        {
            "limit": "100",
            "order": "desc",
            **({"after": f"item_{250 - 100 * page_index}"} if page_index else {}),
        }
        for page_index in range(page_count)
    ]
    if failure_page > 1 and not complete:
        expected_calls.extend(
            {
                "limit": "100",
                "order": "asc",
                **({"after": f"item_{100 * page_index - 1}"} if page_index else {}),
            }
            for page_index in range(failure_page)
        )
    assert server_client.get_calls == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [503, "connection"])
@pytest.mark.parametrize("fallback_failure_page", [None, 1, 2])
@pytest.mark.parametrize("previous_anchor", [None, "previous_anchor"])
async def test_history_load_failed_suffix_falls_back_without_orphan_tool_output(
    failure: int | str,
    fallback_failure_page: int | None,
    previous_anchor: str | None,
) -> None:
    history: list[dict[str, Any]] = [
        {
            "id": f"item_{index}",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": f"instruction {index}"}],
        }
        for index in range(150)
    ]
    history[49] = {
        "id": "item_49",
        "type": "function_call",
        "call_id": "call_1",
        "name": "lookup",
        "arguments": "{}",
    }
    history[50] = {
        "id": "item_50",
        "type": "function_call_output",
        "call_id": "call_1",
        "output": "result",
    }

    class FailingServerClient(_FakeServerClient):
        async def get(
            self, url: str, *, params: dict[str, str] | None = None, timeout: float = 10.0
        ) -> Any:
            assert params is not None
            page_number = 1 + sum(call["order"] == params["order"] for call in self.get_calls)
            failure_page = 2 if params["order"] == "desc" else fallback_failure_page
            if page_number == failure_page:
                self.get_calls.append(dict(params))
                if failure == "connection":
                    raise httpx.ConnectError("history endpoint unavailable")
                return httpx.Response(cast(int, failure))
            return await super().get(url, params=params, timeout=timeout)

    server_client = FailingServerClient(history)
    initial_anchor = {"history": previous_anchor} if previous_anchor is not None else {}
    last_server_item_id = dict(initial_anchor)
    helpers = _build_history_helpers(server_client, last_server_item_id)
    loaded = await helpers.load_history_as_input("history")
    expected_count = 150 if fallback_failure_page is None else (fallback_failure_page - 1) * 100

    assert loaded == helpers.convert_raw_items_to_input(history[:expected_count])
    if expected_count:
        assert loaded[0]["id"] == "item_0"
        assert [item["type"] for item in loaded[49:51]] == [
            "function_call",
            "function_call_output",
        ]
        assert loaded[49]["call_id"] == loaded[50]["call_id"] == "call_1"
    expected_anchor = (
        {"history": f"item_{expected_count - 1}"} if expected_count else initial_anchor
    )
    assert last_server_item_id == expected_anchor
    expected_calls = [
        {"limit": "100", "order": "desc"},
        {"limit": "100", "order": "desc", "after": "item_50"},
        {"limit": "100", "order": "asc"},
        {"limit": "100", "order": "asc", "after": "item_99"},
    ]
    assert server_client.get_calls == expected_calls[: 3 if fallback_failure_page == 1 else 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_page", [1, 2])
async def test_history_load_invalid_json_is_not_retried(invalid_page: int) -> None:
    calls: list[dict[str, str]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        if len(calls) == invalid_page:
            return httpx.Response(200, text="invalid JSON")
        return httpx.Response(
            200,
            json={"data": [{"id": "item_100", "type": "message"}], "has_more": True},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://history.test"
    ) as server_client:
        helpers = _build_history_helpers(server_client, {})
        with pytest.raises(ValueError):
            await helpers.load_history_as_input("history")

    assert len(calls) == invalid_page
    assert all(call["order"] == "desc" for call in calls)


def _build_recovery_app(
    history_items: list[dict[str, Any]],
    *,
    harness_name: str | None = None,
    server_client: _FakeServerClient | None = None,
) -> tuple[FastAPI, _FakeProcessManager, _ScriptedHarnessClient]:
    """Build a runner app with a fake server_client returning history.

    :param history_items: Items returned by GET /v1/sessions/{id}/items.
    :param harness_name: Optional harness override for the resolved spec,
        e.g. ``"codex-native"``.
    :param server_client: Optional fake server client whose GET calls the
        caller inspects; defaults to one serving *history_items*.
    :returns: ``(app, process_manager, harness_client)`` tuple.
    """
    spec_kwargs: dict[str, Any] = {
        "spec_version": 1,
        "name": "recovery-test",
    }
    if harness_name is not None:
        spec_kwargs["executor"] = ExecutorSpec(
            type="omnigent",
            config={"harness": harness_name},
        )
    spec = AgentSpec(**spec_kwargs)
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_r1"}}),
        _sse({"type": "response.output_text.delta", "delta": "recovered"}),
        _sse({"type": "response.completed", "response": {"id": "resp_r1"}}),
    ]
    hc = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(hc)
    if server_client is None:
        server_client = _FakeServerClient(history_items)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )
    return app, pm, hc


async def _fake_auto_create_codex_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Any,
    **kwargs: Any,
) -> SessionResourceView:
    """
    Return a fake Codex terminal without launching native processes.

    :param session_id: Session whose Codex terminal would be created.
    :param resource_registry: Runner resource registry passed by the
        production call site.
    :param publish_event: Event publisher passed by the production call
        site.
    :param kwargs: Auto-create keyword-only arguments.
    :returns: Fake Codex terminal resource for the requested session.
    """
    del resource_registry, publish_event, kwargs
    return SessionResourceView(
        id="terminal_codex_main",
        type="terminal",
        session_id=session_id,
        name="Codex",
    )


@pytest.mark.asyncio
async def test_session_creation_auto_starts_turn_for_unanswered_user_message() -> None:
    """POST /v1/sessions with history ending in a user message starts a recovery turn.

    Breakage this catches: if _run_turn_bg's incomplete-turn detection
    is removed, the session stays idle and the harness receives no POST.
    """
    import asyncio as _aio

    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "5f35011bda530550543bf0c329c309f1",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        # "running" proves the recovery turn was started during
        # session creation. "idle" would mean the incomplete-turn
        # detection didn't fire.
        assert resp.json()["status"] == "running"

        # Wait for the background turn to POST to harness.
        # The scripted harness completes instantly so 0.5s is
        # generous; event-driven sync isn't possible because the
        # turn runs in a fire-and-forget background task.
        await _aio.sleep(0.5)

    # 1 POST = the recovery turn sent full history to the harness.
    # 0 would mean _run_turn_bg never ran (detection broken).
    assert len(hc.posted_bodies) == 1, (
        f"Expected exactly 1 harness POST (recovery turn), "
        f"got {len(hc.posted_bodies)}. 0 = detection broken, "
        f">1 = duplicate turn started."
    )
    # The recovery turn's body must include the unanswered user
    # message in its content (loaded from server history).
    body_content = hc.posted_bodies[0].get("content", [])
    assert body_content[0]["id"] == "item_1"
    assert any(
        item.get("type") == "message" and item.get("role") == "user" for item in body_content
    ), (
        "Recovery turn body must contain the unanswered user message "
        "from history. Empty content means _load_history_as_input "
        "failed or _session_histories wasn't populated."
    )


@pytest.mark.asyncio
async def test_session_creation_does_not_replay_trailing_user_for_codex_native(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Codex-native startup must not replay a trailing user item as recovery.

    Native transcripts are mirrored from Codex. If a Codex turn errors before
    producing an assistant item, Omnigent history can end with the user prompt even
    though Codex already consumed it. Generic crash recovery would treat that
    as an unanswered Omnigent turn and resend the same prompt when ``omnigent
    codex`` reattaches.

    :param monkeypatch: Pytest monkeypatch fixture used to bypass real
        terminal auto-create.
    """
    import asyncio as _aio

    from omnigent.runner import app as runner_app_mod

    session_id = "c5bceafbef391eeff567c144d1d33f3f"
    runner_app_mod._session_histories_ref.pop(session_id, None)

    monkeypatch.setattr(
        runner_app_mod,
        "_auto_create_codex_terminal",
        _fake_auto_create_codex_terminal,
    )

    history = [
        {
            "id": "item_user_failed",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "errored prompt"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history, harness_name="codex-native")

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
            )
            assert resp.status_code == 201
            assert resp.json()["status"] == "idle"
            await _aio.sleep(0.1)
    finally:
        runner_app_mod._session_histories_ref.pop(session_id, None)

    assert hc.posted_bodies == [], (
        "Codex-native session startup must not POST a recovery turn for a "
        "mirrored trailing user item. A POST here means the previous failed "
        "prompt was resent to Codex."
    )


@pytest.mark.asyncio
async def test_codex_native_message_does_not_reload_server_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Codex-native message on a cold history cache must not page stored items.

    Native harnesses mirror their own transcript and only take the latest user
    input, so reading the stored history first only delays the message request.
    On long sessions those sequential page reads outlast the request timeout.

    :param monkeypatch: Pytest monkeypatch fixture used to bypass real
        terminal auto-create.
    """
    from omnigent.runner import app as runner_app_mod

    session_id = "0d6c1f8f2a2e4b7c9e3a5d1b7f9c2e4a"
    runner_app_mod._session_histories_ref.pop(session_id, None)
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal",
        _fake_auto_create_codex_terminal,
    )
    history = [
        {
            "id": f"item_{index}",
            "type": "message",
            "role": "user" if index % 2 == 0 else "assistant",
            "content": [{"type": "input_text", "text": f"stored {index}"}],
        }
        for index in range(250)
    ]
    server_client = _FakeServerClient(history)
    app, _pm, hc = _build_recovery_app(
        history, harness_name="codex-native", server_client=server_client
    )

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
            )
            assert resp.status_code == 201
            server_client.get_calls.clear()

            resp2 = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
                    "model": "test-agent",
                    "content": [{"type": "input_text", "text": "next native prompt"}],
                    "persisted_item_id": "msg_native_next",
                },
            )
            assert resp2.status_code == 202
            await poll_until_async(lambda: len(hc.posted_bodies) == 1, timeout_s=budget(5.0))
    finally:
        runner_app_mod._session_histories_ref.pop(session_id, None)

    history_page_reads = [call for call in server_client.get_calls if call.get("limit") == "100"]
    assert history_page_reads == [], (
        f"Codex-native message intake paged stored history: {history_page_reads}"
    )
    user_ids = [
        item.get("id") for item in hc.posted_bodies[0]["content"] if item.get("role") == "user"
    ]
    assert user_ids == ["msg_native_next"]


@pytest.mark.asyncio
async def test_catch_up_scan_skips_codex_native_history_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Catch-up scan must not replay mirrored Codex-native transcript items.

    Native sessions can enter ``_session_histories`` through normal turn
    processing, not only through ``POST /v1/sessions`` history recovery.
    If catch-up scan treats that native history like a runner-native
    conversation, a tunnel reconnect can fetch a mirrored trailing user
    item and dispatch a duplicate recovery turn to Codex.

    :param monkeypatch: Pytest monkeypatch fixture used to bypass real
        terminal auto-create.
    """
    import asyncio as _aio

    from omnigent.runner import app as runner_app_mod

    session_id = "97990a9c3b849bb4710a9fb1e9fdc6c8"
    saved_histories = dict(runner_app_mod._session_histories_ref)
    runner_app_mod._session_histories_ref.clear()
    missed_user_item = {
        "id": "item_missed_user",
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "already typed natively"}],
    }
    server_client = _FakeServerClient([missed_user_item])
    spec = AgentSpec(
        spec_version=1,
        name="catchup-codex-native",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "codex-native"},
        ),
    )
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_catchup"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_catchup"}}),
        ]
    )
    pm = _FakeProcessManager(hc)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    monkeypatch.setattr(
        runner_app_mod,
        "_auto_create_codex_terminal",
        _fake_auto_create_codex_terminal,
    )

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
            )
            assert resp.status_code == 201
            assert resp.json()["status"] == "idle"

            # Simulate the turn-processing paths that already populated
            # native in-memory history before a tunnel reconnect.
            runner_app_mod._session_histories_ref[session_id] = [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "prior native output"}],
                }
            ]

            server_client.get_calls.clear()
            await app.state.catch_up_scan()
            await _aio.sleep(0.1)
    finally:
        runner_app_mod._session_histories_ref.clear()
        runner_app_mod._session_histories_ref.update(saved_histories)

    assert server_client.get_calls == [], (
        "Catch-up scan must skip Codex-native sessions before fetching Omnigent "
        "items. A GET here means reconnect recovery can observe mirrored "
        "native transcript items and replay them."
    )
    assert hc.posted_bodies == [], (
        "Catch-up scan must not dispatch a recovery turn for a Codex-native "
        "session already present in _session_histories. A POST here means the "
        "mirrored native user item was resent to Codex."
    )


@pytest.mark.asyncio
async def test_session_creation_stays_idle_for_completed_conversation() -> None:
    """POST /v1/sessions with history ending in an assistant message stays idle.

    Breakage this catches: if incomplete-turn detection triggers on
    assistant messages, the runner would start spurious recovery turns.
    """
    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
        },
        {
            "id": "item_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "hi"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "92613c24e132e95e80519e59b2134a38",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        # "idle" proves no recovery turn was started. "running"
        # would mean the detection falsely triggered on a completed
        # conversation.
        assert resp.json()["status"] == "idle"

    # 0 POSTs confirms the harness was never called.
    assert len(hc.posted_bodies) == 0, (
        f"Expected 0 harness POSTs for idle session, "
        f"got {len(hc.posted_bodies)}. >0 = spurious recovery turn."
    )


@pytest.mark.asyncio
async def test_session_creation_auto_starts_turn_for_pending_tool_call() -> None:
    """POST /v1/sessions with history ending in a function_call starts a recovery turn.

    Breakage this catches: if the detection only checks for user
    messages and misses pending tool calls, tool-interrupted sessions
    would stay stuck after crash recovery.
    """
    import asyncio as _aio

    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "run ls"}],
        },
        {
            "id": "item_2",
            "type": "function_call",
            "call_id": "call_1",
            "name": "sys_os_shell",
            "arguments": "{}",
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "f74b6cc12acef4605aa5808eb214b53c",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "running"

        await _aio.sleep(0.5)

    # 1 POST = recovery turn for the pending tool call.
    assert len(hc.posted_bodies) == 1, (
        f"Expected 1 harness POST (recovery for pending tool_call), "
        f"got {len(hc.posted_bodies)}. 0 = detection missed "
        f"function_call items."
    )


@pytest.mark.asyncio
async def test_session_creation_no_recovery_for_empty_history() -> None:
    """POST /v1/sessions with no history stays idle (fresh session).

    Breakage this catches: if the detection crashes on empty history
    (e.g. IndexError on last item), session creation would fail.
    """
    app, _pm, hc = _build_recovery_app([])

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "19f000886345b9519ac5977b97d3a795",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "idle"

    assert len(hc.posted_bodies) == 0, (
        "Fresh session with no history must not trigger a recovery turn."
    )


@pytest.mark.asyncio
async def test_history_load_paginates_beyond_100_items() -> None:
    """_load_history_as_input must paginate when history exceeds one page.

    Breakage this catches: if the history loader fetches only one page
    (limit=100) and doesn't follow has_more, conversations with >100
    items would silently lose early history.
    """
    import asyncio as _aio

    # 150 items — requires 2 pages at limit=100.
    history = [
        {
            "id": f"item_{i}",
            "type": "message",
            "role": "user" if i % 2 == 0 else "assistant",
            "content": [{"type": "input_text", "text": f"msg {i}"}],
        }
        for i in range(150)
    ]
    # Last item is assistant (i=149, odd) so no recovery turn —
    # we're testing pagination, not recovery.
    server_client = _FakeServerClient(history)
    spec = AgentSpec(spec_version=1, name="paginate-test")
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_p"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_p"}}),
    ]
    hc = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(hc)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        # Create session — loads history via pagination.
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "1371f04fe2cf189fe4246131ddff016d",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "idle"

        # Now send a message to trigger a turn — the turn uses
        # _session_histories which should have all 150 items.
        resp2 = await client.post(
            "/v1/sessions/1371f04fe2cf189fe4246131ddff016d/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test",
                "content": [{"type": "input_text", "text": "final"}],
            },
        )
        assert resp2.status_code == 202
        await _aio.sleep(0.5)

    # The server_client should have been called multiple times
    # (pagination). 2 pages for 150 items at limit=100.
    # get_calls[0] has no after cursor (first page).
    # get_calls[1] has after=item_50 (second page, descending order).
    assert len(server_client.get_calls) >= 2, (
        f"Expected at least 2 GET calls (pagination), "
        f"got {len(server_client.get_calls)}. "
        f"1 = pagination broken, loader only fetched first page."
    )
    # The harness received the turn with all history in content.
    assert len(hc.posted_bodies) >= 1
    body_content = hc.posted_bodies[0].get("content", [])
    # Must have at least 150 items from the server (the paginated
    # history) plus the new user message. If only 100, pagination
    # stopped at the first page.
    assert len(body_content) > 100, (
        f"Expected >100 history items (all 150 paginated + new "
        f"user msg), got {len(body_content)}. If <=100, pagination "
        f"broke and only one page was loaded."
    )
    assert len(body_content) >= 151, (
        f"Expected at least 151 items (150 server + 1 new), "
        f"got {len(body_content)}. Some server items were dropped."
    )


@pytest.mark.asyncio
async def test_resume_sends_full_history_plus_new_message_to_harness() -> None:
    """Resumed session sends prior history + new user message to the harness.

    Simulates the resume scenario: session was created with a completed
    conversation (user + assistant), then a new message is sent. The
    harness must receive ALL prior history items concatenated with the
    new user message so the LLM has full context.

    Breakage this catches: if _session_histories doesn't include the
    new user message from post_session_events, the harness only sees
    the stale server history (missing the new prompt). If the history
    load fails, the harness sees only the new message (no context).
    """
    import asyncio as _aio

    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Preresume"}],
        },
        {
            "id": "item_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hello from preresume"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "b76becb60586615cf61d0894efbbbfe0",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        # History ends with assistant — session stays idle (no recovery).
        assert resp.status_code == 201
        assert resp.json()["status"] == "idle"

        # Now send a new message (simulating user typing after resume).
        resp2 = await client.post(
            "/v1/sessions/b76becb60586615cf61d0894efbbbfe0/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "Postresume"}],
                "persisted_item_id": "msg_postresume",
            },
        )
        # 202 = turn started in background.
        assert resp2.status_code == 202

        await _aio.sleep(0.5)

    # Harness received exactly 1 POST (the new turn).
    assert len(hc.posted_bodies) == 1, (
        f"Expected 1 harness POST (resume turn), got {len(hc.posted_bodies)}. "
        f"0 = turn never started, >1 = duplicate turn."
    )
    body = hc.posted_bodies[0]
    content = body.get("content", [])

    # Content must include at least 3 items: user("Preresume"),
    # assistant("Hello from preresume"), user("Postresume").
    # If only 1, history loading failed. If only 2, the new
    # message wasn't appended to _session_histories.
    # Note: the fake harness stores a dict reference, not a copy.
    # The proxy_stream appends the scripted assistant response to
    # the shared _session_histories list AFTER the harness call,
    # so posted_bodies may show 4 items instead of the 3 the
    # production harness actually received (httpx serializes at
    # call time). Assert >= 3 to cover both shapes.
    assert len(content) >= 3, (
        f"Expected >= 3 history items (2 prior + 1 new), got {len(content)}. Items: {content}"
    )
    # First item: original user message from server history.
    assert content[0].get("type") == "message"
    assert content[0].get("role") == "user"

    # Second item: assistant response from server history.
    assert content[1].get("type") == "message"
    assert content[1].get("role") == "assistant"

    # Third item: the new user message sent after resume.
    assert content[2].get("type") == "message"
    assert content[2].get("role") == "user"
    assert content[2]["id"] == "msg_postresume"
    user_content = content[2].get("content", [])
    # Verify the new message text made it through.
    assert any(
        block.get("text") == "Postresume"
        for block in (user_content if isinstance(user_content, list) else [])
    ), f"New user message 'Postresume' not found in harness content. Content[2]: {content[2]}"


@pytest.mark.asyncio
async def test_compaction_item_in_history_expands_and_discards_prior() -> None:
    """History loading expands compaction items and discards pre-compaction items.

    Breakage this catches: if _convert_raw_items_to_input drops compaction
    items (the old behavior), the harness receives the full uncompacted
    history — context window overflow on long conversations. If it doesn't
    discard pre-compaction items, the summary is prepended but the original
    items remain — defeating the point of compaction.
    """
    import asyncio as _aio

    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "old msg"}],
        },
        {
            "id": "item_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "old reply"}],
        },
        {
            "id": "item_3",
            "type": "compaction",
            "summary": "User asked about old stuff. Assistant replied.",
            "last_item_id": "item_2",
            "model": "test-model",
            "token_count": 20,
        },
        {
            "id": "item_4",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "new msg"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        # Session has a trailing user message → crash recovery fires.
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "f29d4764cd2a1682c103dff3562976eb",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "running"
        await _aio.sleep(0.5)

    # The harness received the recovery turn.
    assert len(hc.posted_bodies) == 1, (
        f"Expected 1 harness POST (recovery turn), got {len(hc.posted_bodies)}."
    )
    content = hc.posted_bodies[0].get("content", [])

    # 3 items expected: synthetic-user (compaction request),
    # synthetic-assistant (summary), post-compaction user msg.
    # If 5, pre-compaction items weren't discarded.
    # If 1, the compaction item was dropped entirely.
    assert len(content) >= 3, (
        f"Expected >= 3 items (2 synthetic + 1 post-compaction user), "
        f"got {len(content)}. If 1, compaction items are dropped. "
        f"Items: {content}"
    )
    # First item: synthetic user requesting summary.
    assert content[0]["role"] == "user"
    assert "summary" in content[0]["content"][0]["text"].lower()

    # Second item: synthetic assistant with the summary text.
    assert content[1]["role"] == "assistant"
    assert content[1]["content"][0]["text"] == (
        "User asked about old stuff. Assistant replied."
    ), "Summary text must match the compaction item's summary field."

    # Third item: the post-compaction user message.
    assert content[2]["role"] == "user"
    assert content[2]["content"] == [{"type": "input_text", "text": "new msg"}], (
        "Post-compaction items must be converted normally."
    )

    # Pre-compaction items ("old msg", "old reply") must NOT appear.
    all_texts = json.dumps(content)
    assert "old msg" not in all_texts, (
        "Pre-compaction user message leaked through — "
        "_convert_raw_items_to_input didn't discard items before the compaction boundary."
    )
    assert "old reply" not in all_texts, "Pre-compaction assistant message leaked through."


@pytest.mark.asyncio
async def test_error_item_in_history_is_surfaced_as_error_block_not_dropped() -> None:
    """History loading surfaces ``error`` items as typed ERROR blocks, not dropped (#1108).

    Breakage this catches: ``_convert_raw_items_to_input`` used to drop every
    item that wasn't message / function_call / function_call_output, so an
    ``error`` item recorded for a failed turn vanished on history reload — the
    next turn replayed as if the failure had never happened ("silent success").

    The converter now preserves each error item as a typed ``error`` item
    (the ``ErrorData`` shape: ``source`` / ``code`` / ``message``). The fix is
    specifically NOT a synthetic user-role ``input_text`` message: that would
    keep the text visible but mis-attribute the failure to the user's input
    and lose the error semantics. This test pins the typed-error shape and
    guards against a regression back to the user-message shim.
    """
    import asyncio as _aio

    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "do the thing"}],
        },
        {
            "id": "item_2",
            "type": "error",
            "response_id": "resp_failed",
            "source": "execution",
            "code": "codex_turn_error",
            "message": "401 Unauthorized: ChatGPT login expired",
        },
        {
            "id": "item_3",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "try again"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        # Trailing user message → crash recovery starts a turn, replaying history.
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "e65fe670b242ca2ea48eb8930779d5ff",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["status"] == "running"
        await _aio.sleep(0.5)

    assert len(hc.posted_bodies) == 1, (
        f"Expected 1 harness POST (recovery turn), got {len(hc.posted_bodies)}."
    )
    content = hc.posted_bodies[0].get("content", [])
    error_items = [
        item for item in content if isinstance(item, dict) and item.get("type") == "error"
    ]
    # The error item survived the converter as a typed ERROR block.
    assert len(error_items) == 1, (
        "Expected exactly one typed 'error' item in the converted history; "
        f"got {len(error_items)}. If 0, the error item was dropped (the "
        "silent-success regression) or wrongly mapped to another type."
    )
    error_item = error_items[0]
    assert error_item["message"] == "401 Unauthorized: ChatGPT login expired"
    # The stable code/source round-trip so the failure stays attributable.
    assert error_item["code"] == "codex_turn_error"
    assert error_item["source"] == "execution"
    # Crucially, the error is NOT mis-attributed as a user input_text message.
    user_texts = [
        block.get("text", "")
        for item in content
        if isinstance(item, dict) and item.get("type") == "message" and item.get("role") == "user"
        for block in (item.get("content") or [])
        if isinstance(block, dict)
    ]
    assert not any("401 Unauthorized" in text for text in user_texts), (
        "Error text leaked into a user message — it must be a typed error block, not user input."
    )


@pytest.mark.asyncio
async def test_crash_recovery_with_compaction_uses_post_compaction_history() -> None:
    """Crash recovery after compaction sees only post-compaction items.

    Breakage this catches: if crash recovery sees pre-compaction items,
    it might start a spurious recovery turn for an item that's already
    been summarized.
    """
    history = [
        {
            "id": "item_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "old"}],
        },
        {
            "id": "item_2",
            "type": "compaction",
            "summary": "Prior context summarized.",
            "last_item_id": "item_1",
            "model": "test-model",
            "token_count": 10,
        },
        {
            "id": "item_3",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "post-compaction reply"}],
        },
    ]
    app, _pm, hc = _build_recovery_app(history)

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "ebfd802a516c4aa95f33f58c894aad31",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert resp.status_code == 201
        # History ends with assistant message (post-compaction) → idle.
        # If crash recovery saw the pre-compaction user message ("old"),
        # it would incorrectly start a recovery turn.
        assert resp.json()["status"] == "idle", (
            "Session should be idle — history ends with an assistant message "
            "after the compaction boundary. 'running' would mean crash recovery "
            "looked at pre-compaction items."
        )

    # No harness POSTs — idle session.
    assert len(hc.posted_bodies) == 0, (
        f"Expected 0 harness POSTs for idle post-compaction session, got {len(hc.posted_bodies)}."
    )


class _OverflowThenSuccessHarnessClient:
    """Harness that returns context-window overflow on first call, success on second.

    Used by the reactive compaction test. The first POST returns a
    ``response.failed`` SSE event with ``context_length_exceeded``.
    The second POST returns normal ``response.completed``.

    :param success_frames: SSE frames to return on the second call.
    """

    def __init__(self, success_frames: list[str]) -> None:
        """Initialize with success frames for the retry."""
        self.posted_bodies: list[dict[str, Any]] = []
        self._success_frames = success_frames
        self.patched_events: list[dict[str, Any]] = []
        self._call_count = 0

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        """First call returns overflow; second returns success."""
        del method, url, timeout
        self.posted_bodies.append(json)
        self._call_count += 1
        if self._call_count == 1:
            overflow_frames = [
                _sse(
                    {
                        "type": "response.failed",
                        "error": {
                            "message": (
                                "context_length_exceeded: 5000 tokens > 4096 "
                                "maximum context length"
                            ),
                            "code": "context_length_exceeded",
                        },
                    }
                ),
            ]
            frames = overflow_frames
        else:
            frames = self._success_frames

        class _StreamCtx:
            status_code = 200

            async def __aenter__(self) -> Any:
                return _ScriptedHarnessClient._StreamHandle(frames, None)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _StreamCtx()

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        """Record PATCH events and return 200."""
        del url, timeout
        self.patched_events.append(json)

        class _Response:
            status_code = 200

            def raise_for_status(self) -> None:
                pass

        return _Response()


class _ForwardBlockingHarnessClient(_BlockingHarnessClient):
    """Blocks the interrupt FORWARD (``.post``) so a test can assert it is awaited."""

    def __init__(
        self,
        sse_frames: list[str],
        gate: asyncio.Event,
        fwd_gate: asyncio.Event,
    ) -> None:
        """
        :param sse_frames: SSE frames returned by the harness stream.
        :param gate: Event that releases the stream after the first frame.
        :param fwd_gate: Event that releases a blocked interrupt forward.
        """
        super().__init__(sse_frames, gate)
        self._fwd_gate = fwd_gate
        self.fwd_seen: asyncio.Event = asyncio.Event()
        self.order: list[str] = []

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        """Stream that records when the blocked turn is cancelled."""
        del method, url, timeout
        self.posted_bodies.append(json)
        self.post_seen.set()
        frames = self._sse_frames
        gate = self._gate
        order = self.order

        class _ForwardBlockingCtx:
            status_code = 200

            async def __aenter__(self) -> _ForwardBlockingHarnessClient._ForwardBlockingHandle:
                return _ForwardBlockingHarnessClient._ForwardBlockingHandle(frames, gate, order)

            async def __aexit__(self, *_: Any) -> None:
                return None

        return _ForwardBlockingCtx()

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        """Block an interrupt forward on ``fwd_gate``; pass other posts through."""
        if isinstance(json, dict) and json.get("type") == "interrupt":
            self.order.append("forward")
            self.fwd_seen.set()
            await self._fwd_gate.wait()
        return await super().post(url, json=json, timeout=timeout)

    class _ForwardBlockingHandle:
        """Stream handle that records cancellation while paused on the gate."""

        status_code = 200

        def __init__(
            self,
            frames: list[str],
            gate: asyncio.Event,
            order: list[str],
        ) -> None:
            """Initialize with frames, gate, and shared order log."""
            self._frames = frames
            self._gate = gate
            self._order = order

        async def aiter_text(self) -> AsyncIterator[str]:
            """Yield first frame, then record cancellation of the blocked turn."""
            try:
                for i, frame in enumerate(self._frames):
                    if i == 1:
                        await self._gate.wait()
                    yield frame
            except asyncio.CancelledError:
                self._order.append("cancel")
                raise


def _build_fwd_blocking_app(
    gate: asyncio.Event,
    fwd_gate: asyncio.Event,
) -> tuple[FastAPI, _FakeProcessManager, _ForwardBlockingHarnessClient]:
    """Build a runner app whose harness stream AND interrupt forward both block.

    :param gate: Releases the harness stream (kept set-never so the turn blocks).
    :param fwd_gate: Releases a blocked interrupt forward.
    :returns: ``(app, process_manager, harness_client)`` tuple.
    """
    # Use the test-only harness so _build_spawn_env_from_spec returns None
    # without reading provider config. The test seeds _session_spec_cache via
    # POST /v1/sessions before sending the turn.
    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "runner-test-default"}),
    )
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_fwd"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_fwd"}}),
    ]
    harness_client = _ForwardBlockingHarnessClient(sse_frames, gate, fwd_gate)
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    return app, pm, harness_client


@pytest.mark.asyncio
async def test_interrupt_forwards_to_harness_before_cancelling() -> None:
    """Forward-first: the interrupt is awaited to the harness BEFORE the cancel.

    The harness must receive the interrupt while its turn is still in-flight, so
    its handler engages (cancels the turn + drops the claude-sdk session).
    Cancel-first closed the runner's harness stream first, so the interrupt 404'd
    and the session was never dropped — the next message then resumed the
    abandoned turn and the agent ran one message behind. Here the harness's
    interrupt ``.post`` blocks; the interrupt route must NOT complete until the
    forward is released, proving the forward is awaited first. Cancel-first
    (backgrounded forward) would let the route return immediately.
    """
    import asyncio as _aio

    from omnigent.runner.app import _session_histories_ref

    gate = _aio.Event()  # stream blocks forever
    fwd_gate = _aio.Event()  # interrupt forward blocks until released
    app, _pm, _hc = _build_fwd_blocking_app(gate, fwd_gate)

    async with _runner_client(app) as client:
        conv_id = "d741917a64f51f2d41226b88d53daf58"
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_fwd_test"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "go"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code == 202
        # Await these events / the interrupt task directly rather than through
        # asyncio.wait_for: a wall-clock timeout races task completion when the
        # loaded misc shard starves the event loop — the interrupt could return
        # 204 yet still raise TimeoutError because the timer fired first. pytest's
        # global --timeout guards against a genuine hang.
        await _hc.post_seen.wait()

        # The interrupt route must block on the (still-blocked) harness forward —
        # forward-first awaits it before cancelling. If it completes here, the
        # forward was backgrounded (cancel-first) and the harness never got the
        # interrupt in-flight.
        int_task = _aio.create_task(
            client.post(f"/v1/sessions/{conv_id}/events", json={"type": "interrupt"})
        )
        # Wait until the route is actually blocked on fwd_gate — deterministic
        # proof the forward is in-flight. This replaces a flaky 0.5 s sleep that
        # could race on loaded CI machines.
        await _hc.fwd_seen.wait()
        assert not int_task.done(), "interrupt must await the harness forward (forward-first)"
        assert _hc.order == ["forward"]

        # Release the forward → the harness gets the interrupt, then the cancel runs.
        fwd_gate.set()
        int_resp = await int_task
        assert int_resp.status_code == 204, int_resp.text
        assert _hc.order == ["forward", "cancel"]
        markers = _interrupt_markers(list(_session_histories_ref.get(conv_id, [])))

    assert len(markers) == 1, (
        f"interrupt must forward to the harness then finalize the turn with one "
        f"marker; got {len(markers)}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("external_item", [False, True], ids=["cold", "external-item-race"])
async def test_cold_forward_keeps_initiating_item_id(external_item: bool) -> None:
    """A later external item in history must not take over the forwarded prompt."""
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    current = {
        "id": "msg_current",
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "same text"}],
    }
    external = {**current, "id": "msg_external"}
    history = [current, external] if external_item else [current]
    app, _pm, harness = _build_recovery_app(history)
    async with _runner_client(app) as client:
        # No initialized session/cache: forward loads the already-persisted items.
        response = await client.post(
            f"/v1/sessions/cold-input-id-{external_item}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "agent",
                "content": current["content"],
                "persisted_item_id": current["id"],
            },
        )
        assert response.status_code == 202, response.text
        await poll_until_async(
            lambda: bool(harness.posted_bodies) and not app.state.active_turns, timeout_s=5
        )
    content = harness.posted_bodies[0]["content"]
    user_items = [item for item in content if item.get("role") == "user"]
    assert [item["id"] for item in user_items] == (
        ["msg_external", "msg_current"] if external_item else ["msg_current"]
    )
    messages = _translate_input_to_messages(user_items)
    assert messages[-1]["input_item_id"] == "msg_current"


@pytest.mark.parametrize("token", ["aB0_" * 10 + "-xY", "short-token", "z"])
async def test_session_stream_redacts_runner_credentials(token: str) -> None:
    from copy import deepcopy

    from omnigent.runtime import pending_elicitations
    from tests.runner.event_samples import credential_output

    output, clean = credential_output(token)
    event = {"type": "response.output_item.done", **output}
    prompt = {
        "type": "response.elicitation_request",
        "elicitation_id": "redaction-prompt",
        **output,
    }
    original = deepcopy(event)
    session_id = "redaction-output"
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=token)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        queue.put_nowait(event)
        queue.put_nowait(None)
        app.state.session_event_queues[session_id] = queue
        pending_elicitations.record_publish(session_id, prompt)
        try:
            async with _runner_client(app) as client:
                response = await client.get(
                    f"/v1/sessions/{session_id}/stream",
                    headers={"authorization": f"Bearer {token}"},
                )
            assert response.status_code == 200
            events = [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ") and line != "data: [DONE]"
            ]
            assert events == [
                {"type": "session.heartbeat"},
                {"type": prompt["type"], "elicitation_id": "redaction-prompt", **clean},
                {"type": event["type"], **clean},
            ]
            assert event == original
            assert pending_elicitations.snapshot_for(session_id) == [prompt]
        finally:
            pending_elicitations.resolve(session_id, "redaction-prompt")


async def test_direct_response_redacts_runner_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    from omnigent.runtime.harnesses import _HARNESS_MODULES
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
    from tests.runner.event_samples import credential_neighbor_output

    monkeypatch.setitem(_HARNESS_MODULES, "redaction-test", "tests._fixtures.runner_test_harness")
    token, _, _ = credential_neighbor_output()
    with tempfile.TemporaryDirectory(prefix="redaction-harness-", dir="/tmp") as root:
        manager = HarnessProcessManager(tmp_parent=Path(root))
        await manager.start(sweep_orphans=False)
        try:
            async with httpx.AsyncClient(
                base_url="http://server.test",
                transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
            ) as server:
                app = create_runner_app(
                    server_client=server, process_manager=manager, auth_token=token
                )
                async with _runner_client(app) as client:
                    response = await client.post(
                        "/v1/sessions/redaction-direct/events",
                        params={"stream": True},
                        headers={"authorization": f"Bearer {token}"},
                        json={
                            "type": "message",
                            "role": "user",
                            "model": "test/turn-opener",
                            "harness": "redaction-test",
                            "content": [{"type": "input_text", "text": "hello"}],
                        },
                    )
                assert response.status_code == 200, response.text
                queue = app.state.session_event_queues["redaction-direct"]
                published = [queue.get_nowait() for _ in range(queue.qsize())]
                completed = next(
                    event
                    for event in published
                    if isinstance(event, dict) and event.get("type") == "response.completed"
                )
                _, original, expected = credential_neighbor_output(completed["response"]["id"])
                assert completed["response"] == original
                assert original["id"] in response.text
                assert '"status": "completed"' in response.text
                streamed = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: {")
                ]
                assert any(
                    event.get("type") == "response.completed" and event.get("response") == expected
                    for event in streamed
                )
        finally:
            await manager.shutdown()


async def test_held_report_redacts_runner_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S", "0.001")
    token = "held-output-token"
    session_id = "redaction-held-report"
    body = {"content": [{"type": "input_text", "text": token}]}
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=token)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        app.state.session_event_queues[session_id] = queue
        queue.put_nowait(None)
        async with _runner_client(app) as client:
            url = f"/v1/sessions/{session_id}/stream?accepts_input_only_failures=true"
            headers = {"authorization": f"Bearer {token}"}
            assert (await client.get(url, headers=headers)).status_code == 200
            waiter = asyncio.create_task(asyncio.Event().wait())
            app.state.claude_prompt_waiters[session_id] = waiter
            app.state.session_message_buffers[session_id] = [body]

            def report_held() -> bool:
                app.state.has_active_work()
                return session_id not in app.state.claude_prompt_waiters

            try:
                await poll_until_async(report_held, timeout_s=budget(5))
                queue.put_nowait(None)
                response = await client.get(url, headers=headers)
                reports = [
                    json.loads(line[6:])
                    for line in response.text.splitlines()
                    if line.startswith("data: {")
                ]
                [report] = [event for event in reports if event.get("input_only")]
                assert report["input_content"] == [{"type": "input_text", "text": "[REDACTED]"}]
                assert body["content"][0]["text"] == token
            finally:
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter


async def test_runner_stream_redacts_non_json_output() -> None:
    from fastapi.responses import StreamingResponse

    token = "non-json-runner-credential"
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=token)

        @app.get("/redaction-output")
        async def output() -> StreamingResponse:
            return StreamingResponse(
                iter([f"data: ordinary output\n\ndata: not-json {token}\n\ndata: [DONE]\n\n"]),
                media_type="text/event-stream",
            )

        async with _runner_client(app) as client:
            response = await client.get(
                "/redaction-output", headers={"authorization": f"Bearer {token}"}
            )
        assert response.status_code == 200
        assert response.text == (
            "data: ordinary output\n\ndata: not-json [REDACTED]\n\ndata: [DONE]\n\n"
        )


async def test_session_stream_redacts_distinct_runner_credentials() -> None:
    from omnigent.runner.event_redaction import configure_runner_redaction

    auth_token = "shared-credential"
    binding_token = "startup-shared-credential"
    configure_runner_redaction(binding_token)
    event = {"type": "response.output_item.done", "output": [binding_token, auth_token, "q" * 43]}
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=auth_token)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        queue.put_nowait(event)
        queue.put_nowait(None)
        app.state.session_event_queues["distinct-credentials"] = queue
        async with _runner_client(app) as client:
            response = await client.get(
                "/v1/sessions/distinct-credentials/stream",
                headers={"authorization": f"Bearer {auth_token}"},
            )
        assert response.status_code == 200
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {")
        ]
        assert events[-1] == {
            "type": "response.output_item.done",
            "output": ["[REDACTED]", "[REDACTED]", "q" * 43],
        }
        assert event["output"] == [binding_token, auth_token, "q" * 43]


@pytest.mark.parametrize("media_type", ["text/event-stream", "Text/Event-Stream"])
async def test_runner_sse_redaction_drops_content_length(media_type: str) -> None:
    from fastapi.responses import Response

    token = "length-credential-" * 4
    body = "data: " + json.dumps({"text": token}) + "\n\n"
    expected = "data: " + json.dumps({"text": "[REDACTED]"}) + "\n\n"
    assert len(expected) < len(body)
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=token)

        @app.get("/redaction-buffered-output")
        async def output() -> Response:
            return Response(content=body, media_type=media_type)

        async with _runner_client(app) as client:
            response = await client.get(
                "/redaction-buffered-output", headers={"authorization": f"Bearer {token}"}
            )
        assert response.status_code == 200
        assert "content-length" not in response.headers
        assert response.content == expected.encode()


@pytest.mark.parametrize("case", ["no-space", "private-key", "mixed-data", "benign"])
async def test_runner_redacts_joined_sse_data(case: str) -> None:
    from fastapi.responses import StreamingResponse

    from tests.runner.event_samples import sse_redaction_output

    token = "frame-runner-credential"
    body, expected, expected_payload = sse_redaction_output(case, token)
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=token)

        @app.get("/redaction-frame-output")
        async def output() -> StreamingResponse:
            return StreamingResponse(
                iter(body[index : index + 1] for index in range(len(body))),
                media_type="text/event-stream",
            )

        async with _runner_client(app) as client:
            response = await client.get(
                "/redaction-frame-output", headers={"authorization": f"Bearer {token}"}
            )
        assert response.status_code == 200
        assert response.content == expected
        data = []
        for line in response.text.splitlines():
            name, _, value = line.partition(":")
            if name == "data":
                data.append(value.removeprefix(" "))
        assert "\n".join(data) == expected_payload
        if case in {"no-space", "mixed-data"}:
            # The direct-turn consumer decodes only the first data line as JSON.
            first = next(line for line in response.text.split("\n") if line.startswith("data:"))
            assert json.loads(first[5:].strip()) == json.loads(expected_payload)


async def test_runner_redacts_chunked_sse_like_whole_response() -> None:
    from itertools import pairwise

    from fastapi.responses import StreamingResponse

    token = "chunked-runner-credential"
    payload = {"text": token, "kept": "ordinary " * 1024}
    body = ("event: output\r\nid: frame-1\r\ndata:" + json.dumps(payload) + "\r\n\r\n").encode()
    expected = (
        "event: output\nid: frame-1\ndata: "
        + json.dumps({**payload, "text": "[REDACTED]"})
        + "\n\n"
    ).encode()
    cuts = sorted(
        {0, len(body), *range(0, len(body), 31)}
        | {index + 1 for index, value in enumerate(body) if value == 13}
    )
    chunks = [body[start:end] for start, end in pairwise(cuts)]
    assert any(chunk.endswith(b"\r") for chunk in chunks)
    async with httpx.AsyncClient(base_url="http://server.test") as server:
        app = create_runner_app(server_client=server, auth_token=token)

        @app.get("/redaction-chunked-output")
        async def output(fragmented: bool = False) -> StreamingResponse:
            return StreamingResponse(
                iter(chunks if fragmented else [body]), media_type="text/event-stream"
            )

        async with _runner_client(app) as client:
            headers = {"authorization": f"Bearer {token}"}
            whole = await client.get("/redaction-chunked-output", headers=headers)
            fragmented = await client.get(
                "/redaction-chunked-output", params={"fragmented": True}, headers=headers
            )
        assert whole.status_code == fragmented.status_code == 200
        assert whole.content == fragmented.content == expected
