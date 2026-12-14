"""Tests for suppress_recovery_turn in the session-init protocol.

Regression coverage for the race where a server-persisted message appears in
the runner's history load during create_session, causes a recovery turn to
start, and the subsequent message-forward is then buffered (and optionally
double-processed).

The race is exercised via two paths:
1. SDK harness: the server calls session-init *after* persisting the message
   (the managed-sandbox-wake / relaunch path) and then forwards the message.
   Without suppress_recovery_turn the runner would start a recovery turn from
   history, see _active_turns occupied when the forward arrives, buffer it,
   and process it a second time once the recovery turn finishes.
2. The fix: suppress_recovery_turn=True in the session-init envelope causes
   the runner to skip the recovery-turn check, leaving _active_turns empty so
   the forward triggers the turn exactly once.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.runner import create_runner_app
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_history import CANCELLATION_MARKER_TEXT
from omnigent.runner.session_init_protocol import (
    build_runner_session_init_payload,
)
from omnigent.session_recovery import RECOVERY_NOTICE, RECOVERY_PROMPT
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.browser import BROWSER_TOOL_NAMES
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)

# ── helpers ────────────────────────────────────────────────────────────


AGENT_ID = "ag_recover_test"
SESSION_ID = "conv_recover_test"

_PENDING_USER_MESSAGE = {
    "id": "msg_001",
    "type": "message",
    "role": "user",
    "content": [{"type": "input_text", "text": "hello from history"}],
}
_ITEMS_PAGE = {
    "object": "list",
    "data": [_PENDING_USER_MESSAGE],
    "has_more": False,
}


class _HistoryServerClient:
    """Returns one pre-persisted user message from GET /items.

    Simulates the server state after the message has been persisted to DB
    but before the forward reaches the runner — exactly the window that
    causes the recovery-turn race.
    """

    class _Resp:
        status_code = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            pass

    async def get(self, url: str, **kwargs: Any) -> _Resp:
        del kwargs
        if url.rstrip("/").endswith("/items"):
            return self._Resp(_ITEMS_PAGE)
        return self._Resp({})

    async def post(self, url: str, **kwargs: Any) -> _Resp:
        del url, kwargs
        return self._Resp({})

    async def patch(self, url: str, **kwargs: Any) -> _Resp:
        del url, kwargs
        return self._Resp({})


class _CatchUpServerClient(_HistoryServerClient):
    """Return no history until the test exposes a missed user item."""

    def __init__(self) -> None:
        self.expose_item = False

    async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
        del kwargs
        if url.rstrip("/").endswith(f"/sessions/{SESSION_ID}/items"):
            page = _ITEMS_PAGE if self.expose_item else {"data": [], "has_more": False}
            return self._Resp(page)
        if url.rstrip("/").endswith("/items"):
            return self._Resp({"data": [], "has_more": False})
        return self._Resp({})


def _build_sdk_app(
    server_client: Any,
    resource_registry: SessionResourceRegistry | None = None,
) -> tuple[FastAPI, _FakeProcessManager, _ScriptedHarnessClient]:
    spec = AgentSpec(spec_version=1, name="t")
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "hi"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(harness_client)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        resource_registry=resource_registry,
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )
    return app, pm, harness_client


def _session_init_payload(
    *,
    suppress_recovery_turn: bool,
    server_version: str = "0.0.0-test",
) -> dict[str, Any]:
    from omnigent.entities import Conversation

    conv = Conversation(
        id=SESSION_ID,
        agent_id=AGENT_ID,
        runner_id="runner_test",
        created_at=0,
        updated_at=0,
        root_conversation_id=SESSION_ID,
    )
    return build_runner_session_init_payload(
        conv,
        server_version=server_version,
        suppress_recovery_turn=suppress_recovery_turn,
    )


def _assert_browser_tools_hidden(body: dict[str, Any]) -> None:
    tool_names = {
        function["name"]
        for tool in body.get("tools", [])
        if isinstance(tool, dict)
        and isinstance((function := tool.get("function")), dict)
        and isinstance(function.get("name"), str)
    }
    assert tool_names, "expected non-browser framework tools to remain advertised"
    assert tool_names.isdisjoint(BROWSER_TOOL_NAMES), (
        "headless internal turn advertised browser tools: "
        f"{sorted(tool_names & BROWSER_TOOL_NAMES)}"
    )


def _init_rows(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Return the ``runner_session_initialized`` attributes in emission order."""
    return [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_session_initialized"
    ]


# ── tests ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_suppress_recovery_turn_prevents_recovery_turn_from_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """suppress_recovery_turn=True: create_session must not start a recovery turn.

    When the runner loads history and finds a pending user message, it would
    normally start a crash-recovery turn.  With suppress_recovery_turn set the
    turn must be suppressed so the server's subsequent message-forward can
    trigger it cleanly.

    Asserts:
    - No turn is running after the session-init POST returns.
    - A subsequent message-forward triggers exactly one turn.
    """
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=True),
        )
        assert init_resp.status_code == 201, init_resp.text

        # Give the event loop a turn — a recovery turn (if started) would now
        # be scheduled and could have updated _active_turns.
        await asyncio.sleep(0)

        # Session must be idle: suppress_recovery_turn suppressed the turn.
        get_resp = await client.get(f"/v1/sessions/{SESSION_ID}")
        assert get_resp.status_code == 200, get_resp.text
        assert get_resp.json().get("status") == "idle", (
            "Session must be idle after session-init with suppress_recovery_turn=True; "
            "a recovery turn was started from history instead."
        )
        (init_row,) = _init_rows(caplog)
        assert init_row["recovery_turn"] == "none"
        assert init_row["suppress_recovery_turn"] is True
        assert init_row["history_len"] == 1

        # Now forward the message — this should trigger exactly one turn.
        forward_resp = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            params={"stream": "true"},
            json={
                "type": "message",
                "role": "user",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "hello"}],
                "persisted_item_id": "msg_001",
            },
        )
        assert forward_resp.status_code == 200, (
            f"Message forward returned {forward_resp.status_code}: {forward_resp.text}"
        )
        _ = forward_resp.text  # drain the streaming response

        assert len(harness.posted_bodies) == 1, (
            f"Expected exactly one harness call (one turn); got {len(harness.posted_bodies)}"
        )


@pytest.mark.asyncio
async def test_without_suppress_recovery_turn_starts_recovery_turn_from_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without suppress_recovery_turn the runner starts a recovery turn from history.

    This documents the pre-fix behaviour: when the session-init envelope does
    NOT carry suppress_recovery_turn=True, the runner sees the persisted user
    message in history and starts a recovery turn immediately.  A subsequent
    forward then finds an active turn and buffers the message.  After the
    recovery turn finishes, _check_and_start_next_turn processes the buffered
    message as a second turn, so the harness is called twice.
    """
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text

        # Let the recovery turn run and complete.
        await asyncio.sleep(0.1)

        # The recovery turn consumed the history message — harness was called once.
        assert len(harness.posted_bodies) == 1, (
            "Expected recovery turn to call the harness once after create_session "
            f"without suppress_recovery_turn; got {len(harness.posted_bodies)}"
        )
        _assert_browser_tools_hidden(harness.posted_bodies[0])
        assert _init_rows(caplog)[0]["recovery_turn"] == "history_resume"

        # Now forward the message: since the recovery turn already ran and
        # _active_turns is now empty, the forward triggers a second turn.
        # (In the original bug, the forward would have been buffered _during_
        # the recovery turn and then replayed after it, resulting in two turns.)
        forward_resp = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            params={"stream": "true"},
            json={
                "type": "message",
                "role": "user",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "hello"}],
                "persisted_item_id": "msg_001",
            },
        )
        assert forward_resp.status_code == 200, (
            f"Message forward returned {forward_resp.status_code}: {forward_resp.text}"
        )
        _ = forward_resp.text  # drain

        # Second turn ran — harness called twice total.
        assert len(harness.posted_bodies) == 2, (
            "Expected two harness calls total (recovery turn + forward-triggered turn); "
            f"got {len(harness.posted_bodies)}"
        )


class _StoppedTurnServerClient(_HistoryServerClient):
    """History of a turn the user stopped: the request, then Stop's cancellation marker."""

    async def get(self, url: str, **kwargs: Any) -> _HistoryServerClient._Resp:
        del kwargs
        if url.rstrip("/").endswith("/items"):
            marker = {
                "id": "msg_002",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": CANCELLATION_MARKER_TEXT}],
            }
            return self._Resp({**_ITEMS_PAGE, "data": [_PENDING_USER_MESSAGE, marker]})
        return self._Resp({})


@pytest.mark.asyncio
async def test_a_stopped_turn_starts_no_recovery_turn(caplog: pytest.LogCaptureFixture) -> None:
    """A history ending on Stop's cancellation marker has nothing to resume on reconnect.

    Reconnect host (``retry_session``) relaunches the runner without
    ``suppress_recovery_turn``; it must not call the model for a turn the user stopped.
    """
    app, _pm, harness = _build_sdk_app(_StoppedTurnServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text
        await asyncio.sleep(0.1)

    assert harness.posted_bodies == []
    (init_row,) = _init_rows(caplog)
    assert init_row["recovery_turn"] == "none"
    assert init_row["history_len"] == 2


@pytest.mark.asyncio
async def test_catch_up_turn_hides_browser_tools_without_renderer_evidence() -> None:
    """Reconnect catch-up fails closed when no renderer hint accompanies the item."""
    from omnigent.runner.app import _session_histories_ref

    server_client = _CatchUpServerClient()
    app, _pm, harness = _build_sdk_app(server_client)

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=True),
        )
        assert init_resp.status_code == 201, init_resp.text

        _session_histories_ref[SESSION_ID] = []
        server_client.expose_item = True
        try:
            await app.state.catch_up_scan()
            for _ in range(100):
                if harness.posted_bodies:
                    break
                await asyncio.sleep(0.01)
        finally:
            _session_histories_ref.pop(SESSION_ID, None)

    assert len(harness.posted_bodies) == 1, "catch-up scan did not start one harness turn"
    _assert_browser_tools_hidden(harness.posted_bodies[0])


@pytest.mark.asyncio
async def test_suppressed_reinitialization_preserves_active_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connected parent's Retry handshake must preserve its in-flight context."""
    from omnigent.runner.app import _session_histories_ref

    started, release = asyncio.Event(), asyncio.Event()
    original = _ScriptedHarnessClient._StreamHandle.aiter_text

    async def gated_stream(handle: Any) -> Any:
        started.set()
        await release.wait()
        async for frame in original(handle):
            yield frame

    monkeypatch.setattr(_ScriptedHarnessClient._StreamHandle, "aiter_text", gated_stream)
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    async with _runner_client(app) as client:
        payload = _session_init_payload(suppress_recovery_turn=True)
        assert (await client.post("/v1/sessions", json=payload)).status_code == 201
        forwarded = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={
                "type": "message",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "new in-flight message"}],
            },
        )
        assert forwarded.status_code == 202, forwarded.text
        await asyncio.wait_for(started.wait(), timeout=5)
        turn = app.state.active_turns[SESSION_ID]
        history = _session_histories_ref[SESSION_ID]
        assert "new in-flight message" in str(history)
        try:
            result = await client.post("/v1/sessions", json=payload)
            assert result.status_code == 201
            assert result.json()["status"] == "running"
            assert app.state.active_turns[SESSION_ID] is turn
            assert not turn.done()
            assert _session_histories_ref[SESSION_ID] is history
        finally:
            release.set()
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 1
        assert (await client.get(f"/v1/sessions/{SESSION_ID}")).json()["status"] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "custom_prompt", [None, RECOVERY_PROMPT, "Check the task checkpoint before continuing."]
)
async def test_explicit_recovery_deduplicates_history_heuristic(
    caplog: pytest.LogCaptureFixture,
    custom_prompt: str | None,
) -> None:
    """Retrying a continuation must not also replay a trailing user item."""
    app, _pm, harness = _build_sdk_app(_HistoryServerClient())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(resume_interrupted_turn=True, recovery_id="same-interruption")
    if custom_prompt is not None:
        payload["session_init"]["recovery_prompt"] = (
            custom_prompt
            if custom_prompt == RECOVERY_PROMPT
            else f"{RECOVERY_NOTICE}\n{custom_prompt}"
        )
    async with _runner_client(app) as client:
        for _ in range(2):
            response = await client.post("/v1/sessions", json=payload)
            assert response.status_code == 201
            turn = app.state.active_turns.get(SESSION_ID)
            if turn is not None:
                await asyncio.wait_for(turn, timeout=5)
    assert len(harness.posted_bodies) == 1
    content = str(harness.posted_bodies[0]["content"])
    assert "hello from history" in content
    assert (RECOVERY_NOTICE in content) is (custom_prompt is not None)
    instruction = (
        custom_prompt
        if custom_prompt is not None and custom_prompt != RECOVERY_PROMPT
        else "Continue the existing task"
    )
    assert instruction in content
    if custom_prompt is not None and custom_prompt != RECOVERY_PROMPT:
        assert "Continue the existing task" not in content
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    messages = _translate_input_to_messages(harness.posted_bodies[0]["content"])
    recovery = next(message for message in messages if instruction in str(message["content"]))
    assert "input_item_id" not in recovery
    raw_recovery = next(
        item for item in harness.posted_bodies[0]["content"] if instruction in str(item)
    )
    assert raw_recovery.get("is_meta", False) is (custom_prompt is not None)
    # The first init started the continuation; the retry saw the consumed
    # recovery id and started nothing.
    rows = _init_rows(caplog)
    assert [row["recovery_turn"] for row in rows] == ["recovery_prompt", "none"]
    assert [row["recovery_id"] for row in rows] == ["same-interruption"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
@pytest.mark.parametrize(
    "before_initialization,pause", [(True, "history"), (False, "history"), (False, "admission")]
)
@pytest.mark.parametrize("native", [False, True], ids=["sdk", "native"])
async def test_stop_fences_delayed_recovery_initialization(
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    before_initialization: bool,
    native: bool,
    pause: str,
) -> None:
    from unittest.mock import AsyncMock

    from starlette.responses import Response

    from omnigent.runner import app as runner_app
    from omnigent.runner.native.interrupt import NativeInterruptRunner

    entered, release = asyncio.Event(), asyncio.Event()

    class PausedHistoryServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            response = await super().get(url, **kwargs)
            if (
                pause == "history"
                and url.endswith(f"/{SESSION_ID}/items")
                and not release.is_set()
            ):
                entered.set()
                await release.wait()
            return response

        async def post(self, url: str, **kwargs: Any) -> Any:
            if url.endswith("/recovery/admit"):
                if pause == "admission" and not release.is_set():
                    entered.set()
                    await release.wait()
                return self._Resp({"admitted": True})
            return await super().post(url, **kwargs)

    app, _pm, harness = _build_sdk_app(PausedHistoryServer())
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(
        resume_interrupted_turn=True, recovery_id="stopped-task", require_recovery_admission=True
    )
    if native:
        payload["session_init"]["snapshot"]["harness_override"] = "cursor-native"
        monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
        monkeypatch.setattr(runner_app, "_resolve_native_spawn_env", AsyncMock(return_value={}))
        monkeypatch.setattr(
            NativeInterruptRunner, "interrupt", AsyncMock(return_value=Response(status_code=204))
        )
        monkeypatch.setattr(
            NativeInterruptRunner, "stop", AsyncMock(return_value=Response(status_code=204))
        )
    async with _runner_client(app) as client:

        async def stop() -> None:
            result = await client.post(
                f"/v1/sessions/{SESSION_ID}/events", json={"type": event_type}
            )
            assert result.status_code == 204, result.text

        if before_initialization:
            await stop()
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            if not before_initialization:
                await stop()
        finally:
            release.set()
        result = await asyncio.wait_for(recovery, timeout=5)
        assert result.status_code == 201, result.text
        assert result.json()["recovery_turn"] == "none"
        assert SESSION_ID not in app.state.active_turns
        assert not harness.posted_bodies
        # An explicit message still works; neither retries nor new recovery ids
        # may revive the stopped work on this runner session.
        result = await client.post(
            f"/v1/sessions/{SESSION_ID}/events",
            params={"stream": "true"},
            json={
                "type": "message",
                "agent_id": AGENT_ID,
                "content": [{"type": "input_text", "text": "New work"}],
            },
        )
        assert result.status_code == 200, result.text
        assert len(harness.posted_bodies) == 1
        for recovery_id in ("stopped-task", "delayed-retry"):
            payload["session_init"]["recovery_id"] = recovery_id
            result = await client.post("/v1/sessions", json=payload)
            assert result.status_code == 201
            assert result.json()["recovery_turn"] == "none"
        assert len(harness.posted_bodies) == 1

        # Parent-owned child restoration keeps its existing recovery behavior.
        if native:
            result = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "turn_completed": True},
                },
            )
            assert result.status_code == 204
        payload["session_init"].update(
            recovery_id="new-child-episode", require_recovery_admission=False
        )
        result = await client.post("/v1/sessions", json=payload)
        assert result.status_code == 201, result.text
        assert result.json()["recovery_turn"] == "recovery_prompt"
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", ["history", "admission"])
async def test_newer_turn_finishing_during_initialization_supersedes_recovery(pause: str) -> None:
    """A completed newer turn must not be followed by a stale recovery prompt."""
    from omnigent.runner.app import _session_histories_ref

    entered, release = asyncio.Event(), asyncio.Event()

    class PausedHistoryServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            response = await super().get(url, **kwargs)
            if (
                pause == "history"
                and url.endswith(f"/{SESSION_ID}/items")
                and not entered.is_set()
            ):
                entered.set()
                await release.wait()
            return response

        async def post(self, url: str, **kwargs: Any) -> Any:
            if url.endswith("/recovery/admit"):
                if pause == "admission" and not entered.is_set():
                    entered.set()
                    await release.wait()
                return self._Resp({"admitted": True})
            return await super().post(url, **kwargs)

    app, _pm, harness = _build_sdk_app(PausedHistoryServer())
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(
        resume_interrupted_turn=True,
        recovery_id="interrupted-task",
        require_recovery_admission=True,
    )
    async with _runner_client(app) as client:
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            response = await client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                params={"stream": "true"},
                json={
                    "type": "message",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "newer instruction"}],
                },
            )
            assert response.status_code == 200, response.text
            assert len(harness.posted_bodies) == 1
            assert SESSION_ID not in app.state.active_turns
            history = _session_histories_ref[SESSION_ID]
        finally:
            release.set()
        assert (await recovery).status_code == 201
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == 1, "recovery repeated a completed newer turn"
        assert _session_histories_ref[SESSION_ID] is history
        await client.post("/v1/sessions", json=payload)
        assert len(harness.posted_bodies) == 1


@pytest.mark.asyncio
async def test_forward_in_flight_during_initialization_skips_history_recovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A runner-connect init must not start a second turn for an in-flight forward.

    The server's runner-connect init sends no suppress flag, while the first
    message for an already-connected runner is forwarded without waiting for
    it. If init's history load sees that persisted message while the forward
    is past its active-turn check, a history_resume turn and the forward's turn
    both reach the harness; a real harness answers the second with 204, which
    the runner reports as ``turn failed (status 204)``.
    """
    from omnigent.runner.app import _session_histories_ref

    # The history cache is module-global; a leftover entry would let the
    # forward skip the history read this test parks on.
    _session_histories_ref.pop(SESSION_ID, None)
    parked = 0
    init_parked, both_parked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class PausedHistoryServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            nonlocal parked
            response = await super().get(url, **kwargs)
            if url.endswith(f"/{SESSION_ID}/items") and not release.is_set():
                parked += 1
                (init_parked if parked == 1 else both_parked).set()
                await release.wait()
            return response

    app, _pm, harness = _build_sdk_app(PausedHistoryServer())
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")
    async with _runner_client(app) as client:
        init = asyncio.create_task(
            client.post("/v1/sessions", json=_session_init_payload(suppress_recovery_turn=False))
        )
        # Init must hold the first history read so it decides after the forward
        # has passed its active-turn check but before that turn starts.
        await asyncio.wait_for(init_parked.wait(), timeout=5)
        forward = asyncio.create_task(
            client.post(
                f"/v1/sessions/{SESSION_ID}/events",
                params={"stream": "true"},
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": AGENT_ID,
                    "content": [{"type": "input_text", "text": "hello from history"}],
                    "persisted_item_id": "msg_001",
                },
            )
        )
        await asyncio.wait_for(both_parked.wait(), timeout=5)
        release.set()
        assert (await init).status_code == 201
        assert (await forward).status_code == 200
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)

    assert len(harness.posted_bodies) == 1, (
        f"expected only the forward's turn; got {len(harness.posted_bodies)} turn-starts"
    )
    (init_row,) = _init_rows(caplog)
    assert init_row["recovery_turn"] == "none"
    assert init_row["forward_in_flight"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statuses, startup_repaint, custom_prompt",
    [
        (("running", "idle"), None, None),
        (("waiting", "idle"), None, None),
        (("running", "idle"), "settled", "Check the task checkpoint before continuing."),
        (("running", "idle"), "busy", None),
    ],
)
async def test_native_activity_during_initialization_distinguishes_turns_from_repaints(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    statuses: tuple[str, str],
    startup_repaint: str | None,
    custom_prompt: str | None,
) -> None:
    """Explicit turns suppress recovery after returning to idle; startup repaints do not."""
    from unittest.mock import AsyncMock

    from omnigent.runner import app as runner_app

    launched = AsyncMock(return_value=True)
    monkeypatch.setattr(runner_app, "_launch_native_terminal", launched)
    monkeypatch.setattr(runner_app, "_resolve_native_spawn_env", AsyncMock(return_value={}))
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedSeedServer(_HistoryServerClient):
        async def get(self, url: str, **kwargs: Any) -> Any:
            response = await super().get(url, **kwargs)
            if url.endswith(f"/{SESSION_ID}/items") and not entered.is_set():
                launched.assert_awaited_once()
                entered.set()
                await release.wait()
            return response

    resources = None
    callbacks = {}
    if startup_repaint:
        from tests.runner.test_resource_registry import _observe_native_with_fake_poller

        callbacks, _, _, resources = await _observe_native_with_fake_poller(tmp_path, SESSION_ID)
    app, _pm, harness = _build_sdk_app(PausedSeedServer(), resources)
    payload = _session_init_payload(suppress_recovery_turn=False)
    payload["session_init"].update(resume_interrupted_turn=True, recovery_id="native-interrupted")
    if custom_prompt is not None:
        payload["session_init"]["recovery_prompt"] = f"{RECOVERY_NOTICE}\n{custom_prompt}"
    payload["session_init"]["snapshot"]["harness_override"] = "cursor-native"
    async with _runner_client(app) as client:
        recovery = asyncio.create_task(client.post("/v1/sessions", json=payload))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            if startup_repaint:
                on_activity, on_idle = callbacks["on_activity"], callbacks["on_idle"]
                assert callable(on_activity) and callable(on_idle)
                on_activity()
                if startup_repaint == "settled":
                    on_idle()
            else:
                for status in statuses:
                    response = await client.post(
                        f"/v1/sessions/{SESSION_ID}/events",
                        json={"type": "external_session_status", "data": {"status": status}},
                    )
                    assert response.status_code == 204, response.text
            assert SESSION_ID not in app.state.active_turns
        finally:
            release.set()
        assert (await recovery).status_code == 201
        if startup_repaint == "busy":
            on_idle = callbacks["on_idle"]
            assert callable(on_idle)
            on_idle()
        turn = app.state.active_turns.get(SESSION_ID)
        if turn is not None:
            await asyncio.wait_for(turn, timeout=5)
        assert len(harness.posted_bodies) == int(startup_repaint is not None)
        if custom_prompt is not None:
            content = str(harness.posted_bodies[0]["content"])
            assert RECOVERY_NOTICE in content
            assert custom_prompt in content
            assert "Continue the existing task" not in content
        assert (await client.post("/v1/sessions", json=payload)).status_code == 201
        assert len(harness.posted_bodies) == int(startup_repaint is not None)


class _RecoveryServerClient(_HistoryServerClient):
    """History with bob's last user input, and a recorder for label PATCHes."""

    def __init__(self, patch_status: int, patch_text: str = "") -> None:
        self.patches: list[dict[str, Any]] = []
        self._patch_status = patch_status
        self._patch_text = patch_text

    async def get(self, url: str, **kwargs: Any) -> Any:
        del kwargs
        if url.rstrip("/").endswith("/items"):
            page = {
                "object": "list",
                "data": [
                    {**_PENDING_USER_MESSAGE, "id": "msg_bob", "created_by": "bob@example.com"}
                ],
                "has_more": False,
            }
            return self._Resp(page)
        return self._Resp({})

    async def patch(self, url: str, **kwargs: Any) -> Any:
        self.patches.append({"url": url, "json": kwargs.get("json")})

        class _Refused:
            status_code = self._patch_status
            text = self._patch_text
            headers: dict[str, str] = {}

            def json(self) -> dict[str, Any]:
                return {}

            def raise_for_status(self) -> None:
                pass

        return _Refused()


_LEGACY_REFUSAL = (
    '{"error":{"code":"invalid_input","message":"label \'omnigent.turn_actor\' '
    'is server-internal and cannot be set by clients"}}'
)


async def _run_recovered_turn(server_client: _RecoveryServerClient) -> Any:
    app, _pm, harness = _build_sdk_app(server_client)
    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json=_session_init_payload(suppress_recovery_turn=False),
        )
        assert init_resp.status_code == 201, init_resp.text
        await asyncio.sleep(0.2)
    return harness


@pytest.mark.asyncio
async def test_a_recovered_turn_on_an_old_server_runs_without_a_pin() -> None:
    """An old server refuses the label; a recovered turn makes no pin, so it runs as on main."""
    server_client = _RecoveryServerClient(400, _LEGACY_REFUSAL)
    harness = await _run_recovered_turn(server_client)
    assert len(harness.posted_bodies) == 1
    assert [p for p in server_client.patches if "omnigent.turn_actor" in str(p["json"])] == []


@pytest.mark.asyncio
async def test_a_recovered_turn_with_factory_off_runs_without_a_pin() -> None:
    """With Factory off the server accepts no pin; a recovered turn makes none and runs."""
    server_client = _RecoveryServerClient(200)
    harness = await _run_recovered_turn(server_client)
    assert len(harness.posted_bodies) == 1
    assert [p for p in server_client.patches if "omnigent.turn_actor" in str(p["json"])] == []
