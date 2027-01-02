"""Tests for subagent status supervision, delivery, and parent wakeups."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import types
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    bridge_dir_for_conversation_id,
)
from omnigent.harnesses.kiro_native import bridge as kiro_native_bridge
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work, tool_dispatch
from omnigent.runner.native import interrupt as native_interrupt
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.util import http_retry
from tests._helpers.polling import poll_until_async
from tests._helpers.providers import isolate_provider_resolution
from tests.runner.conftest import (
    _BlockingHarnessClient,
    _build_app_for_spec,
    _build_interrupt_app,
    _drain_session_event_queue,
    _FakeProcessManager,
    _interrupt_markers,
    _runner_client,
    _ScriptedHarnessClient,
    _spec_resolver_returning,
    _sse,
)
from tests.runner.helpers import NullServerClient
from tests.runner.native_helpers import _harness_spec

# A claude-native turn's response id, as its Stop hook and transcript items carry it.
_CLAUDE_TURN = "resp_claude_5782b18687e6cf8a482fc32d2db5b191"


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["interrupt", "delete", "shutdown", "unknown"])
async def test_background_cancellation_records_request_and_state(
    origin: str, caplog: pytest.LogCaptureFixture
) -> None:
    gate = asyncio.Event()
    app, _pm, harness = _build_interrupt_app(gate)
    conv_id = "cancellation-evidence-session"
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    async with _runner_client(app) as client:
        response = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "ag_int_test",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "private message"}],
                "harness": "openai-agents",
            },
        )
        assert response.status_code == 202
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5)
        if origin == "interrupt":
            response = await client.post(
                f"/v1/sessions/{conv_id}/events", json={"type": "interrupt"}
            )
            assert response.status_code == 204
        elif origin == "delete":
            response = await client.delete(f"/v1/sessions/{conv_id}")
            assert response.status_code == 200
        else:
            if origin == "shutdown":
                app.state.shutting_down.set()
            task = app.state.active_turns[conv_id]
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    [observed] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "runner_turn_cancelled"
    ]
    requested = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "runner_turn_cancel_requested"
    ]
    assert observed.levelno == logging.ERROR
    assert observed.session_id == conv_id
    assert observed.attributes["runner_shutting_down"] == (origin == "shutdown")
    assert observed.attributes["interrupt_marked"] == (origin == "interrupt")
    assert observed.attributes["task_cancel_count"] >= 1
    assert "private" not in json.dumps(observed.attributes)
    if origin in {"interrupt", "delete"}:
        [request] = requested
        assert request.attributes["cancel_origin"] == (
            "interrupt_or_stop" if origin == "interrupt" else "session_delete"
        )
        assert request.attributes["turn_epoch"] == observed.attributes["turn_epoch"]
    else:
        assert not requested


@pytest.mark.asyncio
async def test_interrupt_inserts_cancellation_items_in_history() -> None:
    """Interrupting a turn with dangling function_calls inserts synthetic outputs.

    When the user interrupts mid-tool-chain, any ``function_call``
    items that were emitted by the harness but never received a
    ``function_call_output`` must get synthetic cancelled outputs.
    A cancellation marker message must also be appended so the LLM
    knows the prior turn was incomplete. This matches the DBOS
    path's ``_append_cancellation_item`` behavior.
    """
    import asyncio as _aio

    from omnigent.runner.app import _session_histories_ref

    gate = _aio.Event()
    app, _pm, _hc = _build_interrupt_app(gate)

    async with _runner_client(app) as client:
        conv_id = "85b147537400967b1fb8542367423306"
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_int_test"},
        )
        assert create_resp.status_code == 201, create_resp.text

        # Start the turn — it blocks after the first function_call
        # frame, before the second one and response.completed.
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "do something"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code == 202
        # Let the background turn reach the gate.
        await _aio.sleep(0.1)

        # Send an interrupt while the turn is blocked.
        int_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )
        # The harness stub returns 200; the real scaffold returns
        # 204. Both are success — we care about the side-effect
        # (cancellation items), not the status code.
        assert int_resp.status_code in (200, 204), (
            f"Interrupt must succeed; got {int_resp.status_code}"
        )

        # Release the gate so the harness stream finishes and
        # _on_proxy_stream_end fires with the interrupt flag.
        gate.set()
        await _aio.sleep(0.2)

    # Access the runner's in-memory history for this session.
    histories = _session_histories_ref.get(conv_id, [])

    # The history should contain synthetic function_call_output
    # items for each dangling call_id. call_a was emitted before
    # the gate (always present). call_b may or may not have been
    # emitted depending on timing, but at minimum call_a should
    # have a synthetic output.
    synthetic_outputs = [
        h
        for h in histories
        if h.get("type") == "function_call_output"
        and h.get("output") == "[Cancelled — tool execution was interrupted.]"
    ]
    dangling_calls = [h for h in histories if h.get("type") == "function_call"]
    matched_real_outputs = [
        h
        for h in histories
        if h.get("type") == "function_call_output"
        and h.get("output") != "[Cancelled — tool execution was interrupted.]"
    ]
    dangling_call_ids = {c["call_id"] for c in dangling_calls}
    real_output_call_ids = {o["call_id"] for o in matched_real_outputs}
    orphan_ids = dangling_call_ids - real_output_call_ids
    synthetic_output_call_ids = {o["call_id"] for o in synthetic_outputs}

    # Every orphaned function_call must have a synthetic output.
    # If empty, _append_cancellation_items didn't fire (the interrupt
    # flag wasn't set or wasn't checked in _on_proxy_stream_end).
    assert orphan_ids == synthetic_output_call_ids, (
        f"Every dangling function_call must get a synthetic cancelled "
        f"output. Orphan call_ids={orphan_ids}, synthetic output "
        f"call_ids={synthetic_output_call_ids}. If synthetic is empty, "
        f"_append_cancellation_items was not called on interrupt."
    )

    # Cancellation marker message must be present so the LLM knows
    # the prior output was truncated. If missing, the next turn's
    # context is silently incomplete.
    markers = [
        h
        for h in histories
        if h.get("type") == "message"
        and h.get("role") == "user"
        and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
    ]
    assert len(markers) == 1, (
        f"Expected exactly 1 cancellation marker message, "
        f"got {len(markers)}. If 0, _append_cancellation_items "
        f"didn't insert the marker."
    )


@pytest.mark.asyncio
async def test_interrupt_cancel_floor_finalizes_stuck_turn() -> None:
    """The cancel floor: interrupt force-cancels a turn the harness never finishes.

    Sister to ``test_interrupt_inserts_cancellation_items_in_history``, but the
    gate is NEVER released — the harness stream stays blocked forever, and the
    forwarded interrupt (recorded by the stub but ignored) does not unblock it.
    The turn can therefore only end because the runner force-cancels its turn
    task (``_cancel_active_turn``). If that floor regresses to forward-only, the
    turn stays stuck and no cancellation marker is ever appended.
    """
    import asyncio as _aio

    from omnigent.runner.app import _session_histories_ref

    gate = _aio.Event()  # never set — only the floor's task-cancel can end the turn
    app, _pm, _hc = _build_interrupt_app(gate)

    async with _runner_client(app) as client:
        conv_id = "97d2b96d733e685433e2b3864eb97652"
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_int_test"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "do something"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code == 202
        # Deterministic: the harness stream sets post_seen when it begins, so
        # the turn is in flight and blocked on the gate before we interrupt.
        await _aio.wait_for(_hc.post_seen.wait(), timeout=5.0)

        int_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )
        # The handler awaits the cancel, so the turn is finalized by the time
        # this returns — capture history before the client context tears down.
        assert int_resp.status_code == 204, int_resp.text
        markers = _interrupt_markers(list(_session_histories_ref.get(conv_id, [])))

    assert len(markers) == 1, (
        f"The cancel floor must finalize a stuck turn even though the gate was "
        f"never released; got {len(markers)} interrupted markers. 0 means the "
        f"turn is still blocked — interrupt only forwarded to the harness "
        f"without cancelling the runner turn task."
    )


@pytest.mark.asyncio
async def test_stop_session_cancels_inprocess_turn() -> None:
    """``stop_session`` cancels an in-process harness's in-flight turn.

    For non-native harnesses this used to be a 204 no-op — the sidebar Stop did
    nothing. It now routes through the same cancel floor as interrupt: with the
    gate never released, the blocked turn ends only because stop_session
    force-cancels the turn task. 0 markers means the no-op regressed.
    """
    import asyncio as _aio

    from omnigent.runner.app import _session_histories_ref

    gate = _aio.Event()  # never set
    app, _pm, _hc = _build_interrupt_app(gate)

    async with _runner_client(app) as client:
        conv_id = "422963919abf3c166633d99ea20f2b8e"
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_int_test"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "do something"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code == 202
        # Deterministic: wait for the harness stream to begin (turn in flight,
        # blocked on the gate) before stopping.
        await _aio.wait_for(_hc.post_seen.wait(), timeout=5.0)

        stop_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "stop_session"},
        )
        assert stop_resp.status_code == 204, stop_resp.text
        markers = _interrupt_markers(list(_session_histories_ref.get(conv_id, [])))

    assert len(markers) == 1, (
        f"stop_session must cancel the in-flight in-process turn (was a 204 "
        f"no-op); got {len(markers)} interrupted markers. 0 means stop_session "
        f"still no-ops for non-native harnesses."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_cancel_relays_terminal_the_harness_sends_after_acknowledging(
    event_type: str,
) -> None:
    """A turn's own ``response.cancelled`` relays before the cancel floor fires.

    The in-process harness acknowledges an interrupt once its executor stops and
    streams the terminal, which carries the turn's usage, just afterwards.
    """
    from omnigent.runner.app import _session_event_queues_ref

    usage = {"input_tokens": 50, "output_tokens": 25, "total_tokens": 75}
    gate = asyncio.Event()
    app, _pm, harness = _build_interrupt_app(
        gate,
        sse_frames=[
            _sse({"type": "response.created", "response": {"id": "resp_stop"}}),
            _sse(
                {
                    "type": "response.cancelled",
                    "response": {"id": "resp_stop", "status": "cancelled", "usage": usage},
                }
            ),
        ],
    )
    acknowledge = harness.post

    async def acknowledge_then_finish(
        url: str, *, json: dict[str, Any], timeout: Any = None
    ) -> Any:
        response = await acknowledge(url, json=json, timeout=timeout)
        if json.get("type") == "interrupt":
            asyncio.get_running_loop().call_later(0.05, gate.set)
        return response

    harness.post = acknowledge_then_finish  # type: ignore[method-assign]

    async with _runner_client(app) as client:
        conv_id = f"terminal-relay-{event_type}"
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_int_test"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "do something"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code == 202
        await asyncio.wait_for(harness.post_seen.wait(), timeout=5.0)

        cancel_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": event_type},
        )
        assert cancel_resp.status_code == 204, cancel_resp.text
        published = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

    terminals = [event for event in published if event.get("type") == "response.cancelled"]
    assert [event["response"].get("usage") for event in terminals] == [usage]


@pytest.mark.asyncio
async def test_interrupt_during_setup_phase_recovers_stuck_turn() -> None:
    """Interrupt during the setup phase finalizes the turn — the session isn't stuck.

    A cancel that lands while the turn is still in setup (here: blocked in the
    background turn's spec resolution, before ``_drain_streaming_response`` is
    entered) raises ``CancelledError`` past ``_run_turn_bg``'s
    ``except Exception`` (it's a ``BaseException``), so neither the drain handler
    nor the setup handler cleans up. Without the floor's setup-phase recovery,
    ``_active_turns`` keeps the done task — every later message buffers behind a
    turn that never runs and the session hangs.

    Proof: after the setup-phase interrupt, a NEW message must start a fresh
    turn (its setup re-enters the resolver). With the bug it would be buffered
    behind the stale ``_active_turns`` entry and never run. Also asserts exactly
    one interrupted marker from the cancelled turn.
    """
    import asyncio as _aio

    from omnigent.runner.app import _session_histories_ref

    resolver_gate = _aio.Event()  # released only in teardown → spec resolution blocks
    resolver_entered = _aio.Event()
    spec = AgentSpec(spec_version=1, name="t")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Signal entry, then block so the background turn stalls in setup."""
        del agent_id, session_id
        resolver_entered.set()
        await resolver_gate.wait()
        return spec

    # Frames let the eventual (post-teardown) turn drain cleanly.
    hc = _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_s"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_s"}}),
        ]
    )
    pm = _FakeProcessManager(hc)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    conv_id = "9fb432c546c7dbf9f34c6acbc861b05f"
    # agent_id is required for the background turn's setup to invoke the resolver.
    msg = {
        "type": "message",
        "role": "user",
        "model": "test-agent",
        "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
        "content": [{"type": "input_text", "text": "do something"}],
        "harness": "openai-agents",
    }
    fresh_turn_started = False
    async with _runner_client(app) as client:
        # First turn: the handler returns 202, then the background turn blocks in
        # spec resolution (the setup phase).
        r1 = await client.post(f"/v1/sessions/{conv_id}/events", json=msg)
        assert r1.status_code == 202
        await _aio.wait_for(resolver_entered.wait(), timeout=5.0)

        # Interrupt while the turn is still in setup.
        int_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )
        assert int_resp.status_code == 204, int_resp.text
        markers = _interrupt_markers(list(_session_histories_ref.get(conv_id, [])))

        # The session must accept a new turn. If _active_turns were left stale,
        # this message buffers behind the dead turn and never starts a new one,
        # so the resolver is never re-entered.
        resolver_entered.clear()
        r2 = await client.post(f"/v1/sessions/{conv_id}/events", json=msg)
        assert r2.status_code == 202
        try:
            await _aio.wait_for(resolver_entered.wait(), timeout=5.0)
            fresh_turn_started = True
        except TimeoutError:
            fresh_turn_started = False

        resolver_gate.set()  # release the blocked turn for clean teardown
        await _aio.sleep(0.1)

    assert fresh_turn_started, (
        "After a setup-phase interrupt the session must accept a new turn; the "
        "follow-up message never re-entered spec resolution, so _active_turns was "
        "left stale and the session is stuck (the bug this guards)."
    )
    # Exactly one marker = only the interrupted first turn was finalized.
    assert len(markers) == 1, (
        f"The interrupted setup-phase turn must append exactly one marker; got {len(markers)}."
    )


@pytest.mark.asyncio
async def test_interrupt_marker_instructs_model_to_disregard_abandoned_request() -> None:
    """The cancellation marker tells the model to drop the canceled request.

    The bug this guards against: a marker that only says the assistant
    reply was cut off leaves the canceled user instruction in history,
    so the next turn replays it and the agent follows the abandoned
    request. The marker must explicitly instruct the model not to resume
    the interrupted request and to treat the next user message as current.
    A revert to the old "halted the agent response / may be incomplete"
    text (no disregard instruction) turns this test red.
    """
    import asyncio as _aio

    from omnigent.runner.app import _session_histories_ref

    gate = _aio.Event()
    app, _pm, _hc = _build_interrupt_app(gate)

    async with _runner_client(app) as client:
        conv_id = "86ba5bc9053ae8771fdb988e882f04b5"
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "ag_int_test"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "delete all my files"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code == 202
        await _aio.sleep(0.1)

        int_resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "interrupt"},
        )
        assert int_resp.status_code in (200, 204)

        gate.set()
        await _aio.sleep(0.2)

    histories = _session_histories_ref.get(conv_id, [])
    marker_texts = [
        b.get("text") or ""
        for h in histories
        if h.get("type") == "message" and h.get("role") == "user"
        for b in h.get("content", [])
        if "interrupted" in (b.get("text") or "").lower()
    ]
    assert len(marker_texts) == 1, (
        f"Expected exactly 1 interrupted marker, got {len(marker_texts)}."
    )
    marker = marker_texts[0].lower()
    # "abandoned" framing + an explicit do-not-continue instruction are what
    # make the model drop the canceled request. The old marker had neither;
    # asserting both fails loud if the disregard semantics regress.
    assert "abandon" in marker, (
        f"Marker must frame the prior request as abandoned, got: {marker_texts[0]!r}"
    )
    assert "do not resume or act on" in marker, (
        f"Marker must instruct the model not to continue the interrupted "
        f"request, got: {marker_texts[0]!r}"
    )
    # The original assistant-incomplete disclaimer is still useful context
    # and must be retained alongside the new instruction.
    assert "may be" in marker and "incomplete" in marker, (
        f"Marker should still note the assistant message may be incomplete, "
        f"got: {marker_texts[0]!r}"
    )


@pytest.mark.asyncio
async def test_external_session_status_idle_delivers_forwarded_native_output_to_parent_inbox() -> (
    None
):
    """
    Native idle status completes sub-agent work with AP-forwarded output.

    Native harness transcript items are persisted by Omnigent server, so the
    runner's local history can be empty or stale. A forwarded
    ``data.output`` value must be used for the parent inbox instead of
    falling back to the runner-local history.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.tool_dispatch import execute_tool

    parent_id = "d4cfd8ebd7ef0ae6f6f0c4310d2df7ce"
    child_id = "66a84f142181a489d004f744cc76c67b"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    runner_app._session_histories_ref[child_id] = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "LOCAL_SHOULD_NOT_WIN"}],
        }
    ]
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="native",
    )

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        """Serve the parent TOOL_RESULT policy check."""
        if (
            request.method == "POST"
            and request.url.path == f"/v1/sessions/{parent_id}/policies/evaluate"
        ):
            return httpx.Response(200, json={"result": "POLICY_ACTION_UNSPECIFIED"})
        return httpx.Response(404, json={"error": str(request.url)})

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "AP_NATIVE_DONE"},
                },
            )
        assert resp.status_code == 204, resp.text

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_server_handler),
            base_url="http://server",
        ) as server_client:
            inbox_output = await execute_tool(
                tool_name="sys_read_inbox",
                arguments="{}",
                server_client=server_client,
                conversation_id=parent_id,
                session_inbox=session_inbox,
            )
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
        runner_app._session_histories_ref.pop(child_id, None)

    assert "sub-agent task 66a84f142181a489d004f744cc76c67b completed" in inbox_output
    assert "worker:native returned: AP_NATIVE_DONE" in inbox_output
    assert "LOCAL_SHOULD_NOT_WIN" not in inbox_output


@pytest.mark.asyncio
async def test_external_session_status_running_fans_out_child_busy_to_parent() -> None:
    """
    Native child ``running`` status updates the parent's child-session cache.

    Codex-native and claude-native workers report their real terminal
    lifecycle through ``external_session_status`` after the runner's prompt
    injection turn has already completed. The parent stream must still receive
    a ``session.child_session.updated`` delta with ``busy=True``; otherwise
    Nessie's Agents rail has no durable "Working" signal for native children.
    """
    from omnigent.runner import app as runner_app

    parent_id = "d72e6c2c5866b0f946739fa5a9f964f7"
    child_id = "8c9f35bc1cb0566b101c59941a576689"
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    runner_app._session_event_queues_ref.pop(parent_id, None)
    runner_app._session_event_queues_ref.pop(child_id, None)
    subagent_work.register_child_session(
        child_id,
        parent_session_id=parent_id,
        title="codex:impl",
        tool="codex",
        session_name="impl",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="codex",
        title="impl",
    )
    entry = subagent_work.get_subagent_work(child_id)
    assert entry is not None
    assert entry.status == "launching"

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={"type": "external_session_status", "data": {"status": "running"}},
            )
        assert resp.status_code == 204, resp.text
        entry = subagent_work.get_subagent_work(child_id)
        assert entry is not None
        assert entry.status == "running"

        events = _drain_session_event_queue(runner_app._session_event_queues_ref.get(parent_id))
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work.unregister_child_session(child_id)
        runner_app._session_event_queues_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(child_id, None)

    assert events == [
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": child_id,
            "child": {
                "id": child_id,
                "title": "codex:impl",
                "tool": "codex",
                "session_name": "impl",
                "busy": True,
                "current_task_status": "in_progress",
                "last_task_error": None,
            },
        }
    ]


@pytest.mark.asyncio
async def test_external_status_sequence_coalesces_duplicates_but_emits_task_status_change() -> (
    None
):
    """
    Native status fan-out coalesces duplicates, not task-status changes.

    The child rail should not churn on repeated ``running`` edges, but a rare
    ``idle`` → ``failed`` sequence must still update ``current_task_status``
    from ``"completed"`` to ``"failed"`` even though both edges are non-busy.
    """
    from omnigent.runner import app as runner_app

    parent_id = "75115d379fc444a3731a92c930150c8e"
    child_id = "2d88f6c2b566daadfb256052a0ee5abe"
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    runner_app._session_event_queues_ref.pop(parent_id, None)
    runner_app._session_event_queues_ref.pop(child_id, None)
    subagent_work.register_child_session(
        child_id,
        parent_session_id=parent_id,
        title="codex:impl",
        tool="codex",
        session_name="impl",
    )

    try:
        async with _runner_client(app) as client:
            for status, output in [
                ("running", None),
                ("running", None),
                ("idle", "DONE"),
                ("failed", "BROKEN"),
            ]:
                data = {"status": status}
                if output is not None:
                    data["output"] = output
                resp = await client.post(
                    f"/v1/sessions/{child_id}/events",
                    json={"type": "external_session_status", "data": data},
                )
                assert resp.status_code == 204, resp.text

        events = _drain_session_event_queue(runner_app._session_event_queues_ref.get(parent_id))
    finally:
        subagent_work.unregister_child_session(child_id)
        runner_app._session_event_queues_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(child_id, None)

    assert events == [
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": child_id,
            "child": {
                "id": child_id,
                "title": "codex:impl",
                "tool": "codex",
                "session_name": "impl",
                "busy": True,
                "current_task_status": "in_progress",
                "last_task_error": None,
            },
        },
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": child_id,
            "child": {
                "id": child_id,
                "title": "codex:impl",
                "tool": "codex",
                "session_name": "impl",
                "busy": False,
                "current_task_status": "completed",
                "last_message_preview": "DONE",
            },
        },
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": child_id,
            "child": {
                "id": child_id,
                "title": "codex:impl",
                "tool": "codex",
                "session_name": "impl",
                "busy": False,
                "current_task_status": "failed",
                "last_message_preview": "BROKEN",
            },
        },
    ]


@pytest.mark.asyncio
async def test_external_status_idle_fans_out_forwarded_output_preview_to_parent() -> None:
    """
    Native child ``idle`` status uses AP-forwarded output for rail preview.

    Native terminal transcripts are persisted by AP, not runner-local history.
    A terminal-observed idle edge must therefore fan out the ``data.output``
    value forwarded by AP; otherwise the Agents rail can replace the real
    native reply with stale runner-local text while clearing the spinner.
    """
    from omnigent.runner import app as runner_app

    parent_id = "83676fab214be9a9ba799712c450e385"
    child_id = "ffa0293c16d5a9e5e6c362846277c631"
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    runner_app._session_event_queues_ref.pop(parent_id, None)
    runner_app._session_event_queues_ref.pop(child_id, None)
    runner_app._session_histories_ref[child_id] = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "STALE_RUNNER_HISTORY"}],
        }
    ]
    subagent_work.register_child_session(
        child_id,
        parent_session_id=parent_id,
        title="codex:impl",
        tool="codex",
        session_name="impl",
    )

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "AP_NATIVE_DONE"},
                },
            )
        assert resp.status_code == 204, resp.text

        events = _drain_session_event_queue(runner_app._session_event_queues_ref.get(parent_id))
    finally:
        subagent_work.unregister_child_session(child_id)
        runner_app._session_event_queues_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(child_id, None)
        runner_app._session_histories_ref.pop(child_id, None)

    assert events == [
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": child_id,
            "child": {
                "id": child_id,
                "title": "codex:impl",
                "tool": "codex",
                "session_name": "impl",
                "busy": False,
                "current_task_status": "completed",
                "last_message_preview": "AP_NATIVE_DONE",
            },
        }
    ]


@pytest.mark.asyncio
async def test_external_status_idle_without_output_omits_stale_history_preview() -> None:
    """
    Native child ``idle`` without forwarded output omits stale local text.

    If Omnigent has no authoritative native transcript text to forward, the parent
    rail and parent inbox must not fall back to runner-local history: native
    runner history may be stale because the terminal forwarder owns
    persistence. The inbox receives an explicit empty result so the parent can
    still observe completion without fabricated output.
    """
    from omnigent.runner import app as runner_app

    parent_id = "1dc34bd0fea39227de4779abc14c4b74"
    child_id = "f7423fb08cf726ea957c2f907d85edbd"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    runner_app._session_event_queues_ref.pop(parent_id, None)
    runner_app._session_event_queues_ref.pop(child_id, None)
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    runner_app._session_histories_ref[child_id] = [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "STALE_RUNNER_HISTORY"}],
        }
    ]
    subagent_work.register_child_session(
        child_id,
        parent_session_id=parent_id,
        title="codex:impl",
        tool="codex",
        session_name="impl",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="codex",
        title="impl",
    )

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
        assert resp.status_code == 204, resp.text
        await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)

        events = _drain_session_event_queue(runner_app._session_event_queues_ref.get(parent_id))
    finally:
        subagent_work.unregister_child_session(child_id)
        subagent_work.unregister_subagent_work(child_id)
        runner_app._session_event_queues_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(child_id, None)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
        runner_app._session_histories_ref.pop(child_id, None)

    assert events == [
        {
            "type": "session.child_session.updated",
            "conversation_id": parent_id,
            "child_session_id": child_id,
            "child": {
                "id": child_id,
                "title": "codex:impl",
                "tool": "codex",
                "session_name": "impl",
                "busy": False,
                "current_task_status": "completed",
            },
        }
    ]
    assert session_inbox.qsize() == 1, (
        f"Expected one empty completion in the parent inbox, got {session_inbox.qsize()}."
    )
    delivered = session_inbox.get_nowait()
    assert delivered["status"] == "completed"
    assert delivered["output"] == ""
    assert delivered["output"] != "STALE_RUNNER_HISTORY"
    assert len(server_client.wake_posts) == 1


class _WakeRecordingServerClient(NullServerClient):
    """Records the runner→AP wake POSTs a parent session's ``/events`` receives.

    Subclasses :class:`NullServerClient` so every other runner→AP call still
    gets a benign empty 200; only POSTs to the watched parent's ``/events``
    path are captured. ``wake_seen`` lets a test await the (background) wake
    deterministically instead of sleeping.
    """

    def __init__(self, parent_id: str) -> None:
        """
        :param parent_id: Parent session whose ``/events`` POSTs to capture,
            e.g. ``"bf881b8f7e32add48bfcd6afc476452a"``.
        """
        self._parent_events_path = f"/v1/sessions/{parent_id}/events"
        self.wake_posts: list[dict[str, Any]] = []
        self.wake_seen = asyncio.Event()

    async def post(self, url: str, **kwargs: Any) -> NullServerClient._Response:
        """Capture a wake POST to the watched parent, else defer to the base.

        :param url: Request URL, e.g. ``"/v1/sessions/bf881b8f7e32add48bfcd6afc476452a/events"``.
        :param kwargs: Request kwargs; the wake notice is in ``json``.
        :returns: Stub 200 response from :class:`NullServerClient`.
        """
        if url == self._parent_events_path:
            body = kwargs.get("json")
            if isinstance(body, dict):
                self.wake_posts.append(body)
            self.wake_seen.set()
        return await super().post(url, **kwargs)


@pytest.mark.asyncio
async def test_native_subagent_completion_wakes_idle_parent() -> None:
    """
    A finished native sub-agent wakes its idle parent via a ``/events`` POST.

    nessie's workers are native harnesses whose completion arrives as an
    ``external_session_status: idle`` event. Delivering that completion to the
    parent inbox must ALSO post a ``[System: ...]`` wake notice to the
    *parent's* event stream, so an idle orchestrator takes a continuation turn
    instead of sleeping until the next user message. Without the wake wiring
    the inbox still fills but no parent ``/events`` POST is made — exactly the
    "nessie doesn't know its sub-agent finished" bug this fixes.
    """

    parent_id = "bf881b8f7e32add48bfcd6afc476452a"
    child_id = "7ec2f4cd958a2c2a8c02bd3c03cbacc6"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="claude_code",
        title="auth",
    )

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "WORKER_DONE"},
                },
            )
            assert resp.status_code == 204, resp.text
            # Wake is a background task; await the recorded POST (TimeoutError if none).
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # Delivery still happens: the child result is in the parent inbox. If 0,
    # external_session_status:idle did not deliver the completion at all.
    assert session_inbox.qsize() == 1, (
        f"Expected one completion in the parent inbox, got {session_inbox.qsize()}."
    )
    delivered = session_inbox.get_nowait()
    assert delivered["status"] == "completed"
    assert delivered["output"] == "WORKER_DONE"
    # Exactly one wake notice was POSTed to the PARENT's event stream. If 0,
    # the completion landed in the inbox but the idle parent was never woken
    # (the regression this test guards against).
    assert len(server_client.wake_posts) == 1, (
        f"Expected one wake POST to the parent, got {len(server_client.wake_posts)}."
    )
    wake_text = server_client.wake_posts[0]["data"]["content"][0]["text"]
    # Notice names the finished worker and steers the parent to drain the inbox.
    assert "sub-agent claude_code/auth finished (completed)" in wake_text
    assert "sys_read_inbox" in wake_text


@pytest.mark.asyncio
async def test_external_status_for_untracked_session_does_not_wake() -> None:
    """
    Completing a session that is not a tracked sub-agent wakes nobody.

    This is the loop-safety guarantee: the orchestrator's own turn ending
    routes through the same call site, but it is not registered as anyone's
    child, so ``mark_subagent_work_terminal`` returns an untracked ack and no
    wake is scheduled. A regression that dropped the ``entry is not None`` guard
    would either 500 (None.delivered) or post a spurious wake — both caught here.
    """
    orphan_id = "28e85f4c5fb460c5185e374605bc4364"
    server_client = _WakeRecordingServerClient(orphan_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    # No register_subagent_work for orphan_id — it is nobody's child.
    async with _runner_client(app) as client:
        resp = await client.post(
            f"/v1/sessions/{orphan_id}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "output": "IGNORED"},
            },
        )
        assert resp.status_code == 204, resp.text
        # Let any erroneously-scheduled wake task run before asserting absence.
        for _ in range(5):
            await asyncio.sleep(0)

    # No wake was scheduled because the session is untracked. A non-empty list
    # would mean the orchestrator could wake (and loop on) its own turn-end.
    assert server_client.wake_posts == []
    assert not server_client.wake_seen.is_set()


@pytest.mark.asyncio
async def test_tracked_subagent_status_without_parent_inbox_returns_503() -> None:
    """
    A tracked sub-agent terminal status is not ACKed without parent delivery.

    The parent inbox is the durable handoff point for async sub-agent results.
    If the runner has a child work entry but the parent inbox is missing, a
    204 would tell AP/the forwarder the completion was delivered even though
    the parent can never drain it.
    """

    parent_id = "41bd085f8d34ad9201cd59c372312a1a"
    child_id = "6d17e94dcad6a73de34441f490d140b4"
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="lost-parent",
    )

    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "DONE_BUT_UNDELIVERED"},
                },
            )
        entry = subagent_work.get_subagent_work(child_id)
    finally:
        subagent_work.unregister_subagent_work(child_id)

    assert resp.status_code == 503, resp.text
    assert resp.json()["reason"] == "missing_parent_inbox"
    assert entry is not None
    # The child is terminal, but not delivered; if delivered were True here,
    # the runner would have ACKed a result the parent cannot read.
    assert entry.status == "completed"
    assert entry.delivered is False


def test_subagent_terminal_delivery_retry_uses_latest_undelivered_report() -> None:
    """
    Terminal retry delivers the latest report after the parent inbox reappears.

    A first terminal report can arrive while runner-local parent state is
    missing. The work entry must stay undelivered, but if a later terminal
    report carries newer status/output before the parent inbox returns, the
    parent should receive that latest report rather than stale cancellation
    text from the first failed delivery attempt.
    """

    parent_id = "05f117c03074f5d4b0ebe450f79b0684"
    child_id = "01a9880c1386637a7d0a154ecb2c4a72"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="retry",
    )

    try:
        first_ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="cancelled",
            output="[System: sub-agent stopped]",
        )
        subagent_work._session_inboxes_ref[parent_id] = session_inbox
        second_ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="completed",
            output="DONE_AFTER_RETRY",
        )
        entry = subagent_work.get_subagent_work(child_id)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert first_ack.reason == "missing_parent_inbox"
    assert first_ack.delivered is False
    assert first_ack.delivered_now is False
    assert second_ack.reason == "delivered"
    assert second_ack.delivered is True
    assert second_ack.delivered_now is True
    assert entry is not None
    assert entry.delivered is True
    assert session_inbox.qsize() == 1
    delivered = session_inbox.get_nowait()
    assert delivered["task_id"] == child_id
    assert delivered["status"] == "completed"
    assert delivered["output"] == "DONE_AFTER_RETRY"


def test_stop_after_completed_does_not_downgrade_status() -> None:
    """
    A stop_session arriving after sub-agent completion must not downgrade status.

    Sequence that triggers the bug:
    1. The sub-agent completes — ``mark_subagent_work_terminal("completed")`` is
       called, but delivery fails because the parent inbox is not yet registered.
    2. ``stop_session`` fires — ``mark_subagent_work_terminal("cancelled")`` is
       called with the inbox now available.

    Before the fix, step 2 overwrites ``"completed"`` with ``"cancelled"`` and
    the parent inbox receives the wrong status. After the fix, the first
    terminal status that is not ``"cancelled"`` is preserved: the parent
    receives ``"completed"``.
    """

    parent_id = "aa11bb22cc33dd44aa11bb22cc330001"
    child_id = "aa11bb22cc33dd44aa11bb22cc330002"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="cursor-native",
        title="task",
    )

    try:
        # Sub-agent completes; inbox not yet registered — delivery fails.
        completed_ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="completed",
            output="Task done successfully.",
        )
        assert completed_ack.delivered is False
        assert completed_ack.reason == "missing_parent_inbox"

        # stop_session fires with the inbox now available.
        subagent_work._session_inboxes_ref[parent_id] = session_inbox
        stop_ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="cancelled",
            output="[System: sub-agent stopped]",
        )

        entry = subagent_work.get_subagent_work(child_id)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # The stop report must have triggered delivery, but with the original status.
    assert stop_ack.delivered is True
    assert entry is not None and entry.delivered is True

    assert session_inbox.qsize() == 1
    delivered = session_inbox.get_nowait()
    assert delivered["task_id"] == child_id
    assert delivered["status"] == "completed", (
        f"stop_session must not downgrade 'completed' to 'cancelled'; got {delivered['status']!r}"
    )
    assert delivered["output"] == "Task done successfully."


def test_stop_after_failed_does_not_downgrade_status() -> None:
    """
    A stop_session arriving after a failed sub-agent must not downgrade to cancelled.

    Same race as the completed case but with ``"failed"``: the sub-agent
    reported failure before stop_session arrived, and the parent must see
    ``"failed"`` rather than ``"cancelled"``.
    """

    parent_id = "aa11bb22cc33dd44aa11bb22cc330003"
    child_id = "aa11bb22cc33dd44aa11bb22cc330004"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="cursor-native",
        title="failing-task",
    )

    try:
        failed_ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="failed",
            output="Something went wrong.",
        )
        assert failed_ack.delivered is False

        subagent_work._session_inboxes_ref[parent_id] = session_inbox
        stop_ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="cancelled",
            output="[System: sub-agent stopped]",
        )

        entry = subagent_work.get_subagent_work(child_id)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert stop_ack.delivered is True
    assert entry is not None and entry.delivered is True

    assert session_inbox.qsize() == 1
    delivered = session_inbox.get_nowait()
    assert delivered["status"] == "failed", (
        f"stop_session must not downgrade 'failed' to 'cancelled'; got {delivered['status']!r}"
    )
    assert delivered["output"] == "Something went wrong."


def test_subagent_terminal_delivery_handles_missing_output() -> None:
    """
    Terminal work with no assistant text still delivers a marker payload.

    Native status reporters can emit ``idle`` without a final assistant
    message. That must not become an unstructured ``RuntimeError`` after the
    parent inbox is available.
    """

    parent_id = "9c98fbe12742d712819dd26553a7a9ee"
    child_id = "c2a7357e26dc400e4aa6e5c25c611853"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="empty-output",
    )

    try:
        ack = subagent_work.mark_subagent_work_terminal(
            child_id,
            status="completed",
            output=None,
        )
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert ack.reason == "delivered"
    assert ack.delivered is True
    assert session_inbox.qsize() == 1
    delivered = session_inbox.get_nowait()
    assert delivered["output"] == "[System: sub-agent completed with no output]"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "retry",
        "message-first",
        "failure-after-retry",
        "report-refused",
        "report-refused-same-text",
        "report-refused-no-output",
        "report-during-send",
        "drained-before-retry",
        "nested-parent-away",
        "ended-turn-retried",
        "interrupted-before-retry",
        "retry-wake-lost",
        "recovered-before-retry",
        "recovered-other-turn",
        "recovered-textless",
    ],
)
async def test_known_subagent_status_without_work_entry_returns_503(
    monkeypatch: pytest.MonkeyPatch, _no_wake_backoff: list[float], mode: str
) -> None:
    """
    A runner-known sub-agent session is not ACKed without a work entry.

    After runner state loss, the child session may still report terminal
    status while the child→parent work registry no longer has the handoff
    metadata. Returning 503 forces the AP/forwarder path to preserve the
    failed delivery instead of reporting success. Here the entry can't be
    restored because reading the child's session drops its connection once, so
    the forwarder's retry restores it and delivers the result. A message to the
    child before that retry tracks its turn, as on main, and the retry delivers on an
    entry of its own, never settling the message's dispatch with the earlier turn's
    result: whether the message's turn reports before or after it, with the same text or
    both with none, the child still unreadable, or that reply was already drained. A turn
    that ends while a message is being accepted, its report refused alike, is that
    message's reply, as on main, and the report's retry delivers nothing more. Retries of
    turns refused before the parent interrupts the message's turn, and their repeats, leave
    that dispatch's cancellation fallback armed. A retried turn's failure, posted before the
    parent reads its completion, replaces that completion, once, and still not the message's
    dispatch, nor its receipt. Such a retry's drain keeps the dispatch's
    receipt, and a reconnect re-sends its lost wake. Recovery rebuilding an evicted dispatch
    may deliver a refused turn's reply, though it has no text; that turn's retry then delivers
    nothing more and leaves a newer message's dispatch alone. When recovery read another turn
    with the same text, the retry still delivers its own.
    """
    parent_id = "d3c2b1a0f9e8d7c6b5a4f3e2d1c0b9a8"
    child_id = "38c56dfa64cb80c126c49429f7e482cd"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _MessageAckingWakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    interrupted = mode == "interrupted-before-retry"
    # A kiro worker: its Escape arms the same cancellation fallback a codex interrupt does.
    worker, tree = _harness_spec("kiro-native"), _harness_spec("claude-sdk")
    worker.name, tree.sub_agents = "worker", [worker]
    kiro = await _spec_resolver_returning(tree) if interrupted else None
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
        spec_resolver=kiro,
    )
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    # The parent's own child, as sys_session_create leaves one.
    subagent_work.register_child_session(
        child_id, parent_session_id=parent_id, title="worker", tool="worker", session_name="w"
    )
    # Each names its turn, which a codex forwarder also sends as the report's id.
    turn_1 = {"response_id": "codex_turn_1", "report_id": "codex_turn_1"}
    first: dict[str, Any] = {"status": "idle", "output": "DONE", **turn_1}
    # The message's turn's output, whose report names that turn.
    next_output: str | None = "NEXT"
    if mode == "report-refused-same-text":
        next_output = "DONE"
    elif mode == "report-refused-no-output":
        # The earlier turn failed, the message's completed, neither with output.
        first, next_output = {"status": "failed", **turn_1}, None
    report = {"type": "external_session_status", "data": first}
    refused_first = mode.startswith("report-refused")
    recovered = mode.startswith("recovered")
    # The refused turn's reply, which recovery reads from the transcript, of that turn or not.
    later_output = None if mode == "recovered-textless" else "LATER"
    transcript_turn = "codex_turn_4" if mode == "recovered-other-turn" else "codex_turn_3"
    messaged = mode.startswith(("report-refused", "recovered")) or mode in (
        "message-first",
        "failure-after-retry",
        "drained-before-retry",
        "nested-parent-away",
        "interrupted-before-retry",
        "retry-wake-lost",
    )
    # More turns refused alike, so each terminal path's retry meets the interrupt: a codex turn
    # that failed, and a turn a claude-native Stop hook confirms completed.
    others: list[dict[str, Any]] = [
        {"status": "failed", "output": "FAILED", "response_id": "codex_turn_2"},
        {"status": "idle", "output": "OUTCOME", "turn_completed": True},
    ]
    others[0]["report_id"] = "codex_turn_2"
    others[1].update(response_id=_CLAUDE_TURN, report_id="hook:3:840:1798000000.5")
    if interrupted:
        monkeypatch.setattr(kiro_native_bridge, "inject_interrupt", lambda *_, **__: None)
        monkeypatch.setattr(native_interrupt, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.5)
    taken: dict[str, Any] | None = None
    dispatch: subagent_work._SubagentWorkEntry | None = None

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": child_id,
                "agent_id": "6eadea15d6e06f43d026b25b656a73ec",
                "sub_agent_name": "worker",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        server_client.sessions[child_id] = {"parent_session_id": parent_id}
        during_send = mode == "report-during-send"
        server_client.drop_next_get = not during_send
        try:

            async def message_child() -> subagent_work._SubagentWorkEntry:
                sent = await tool_dispatch.execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": child_id, "message": "Next."}),
                    server_client=server_client,  # type: ignore[arg-type]
                    conversation_id=parent_id,
                )
                assert json.loads(sent) == {"queued": True}
                tracked = subagent_work.get_subagent_work(child_id)
                assert tracked is not None
                return tracked

            async def post(output: str | None, turn: int, status: str = "idle") -> None:
                turn_id = f"codex_turn_{turn}"
                data = {"status": status, "response_id": turn_id, "report_id": turn_id}
                if output is not None:
                    data["output"] = output
                posted = await client.post(
                    f"/v1/sessions/{child_id}/events", json={**report, "data": data}
                )
                assert posted.status_code == 204, posted.text

            if during_send:
                # The message's turn runs and ends while the message is being accepted.
                accepted = server_client.accept_after = asyncio.Event()
                send = asyncio.create_task(message_child())
                await asyncio.wait_for(server_client.message_held.wait(), timeout=5.0)
                await post("", 1, "running")
                server_client.drop_next_get = True
            resp = await client.post(f"/v1/sessions/{child_id}/events", json=report)
            for data in others if interrupted else []:
                server_client.drop_next_get = True
                refused = await client.post(
                    f"/v1/sessions/{child_id}/events", json={**report, "data": data}
                )
                assert refused.status_code == 503, refused.text
            if during_send:
                accepted.set()
                dispatch = await send
                assert dispatch.delivered
            if messaged:
                dispatch = await message_child()
                assert dispatch.status == "running"
            if refused_first or recovered or mode == "drained-before-retry":
                # The message's turn reports first; its dispatch takes it, the child unreadable.
                server_client.drop_next_get = refused_first
                await post(next_output, 2)
            if mode == "drained-before-retry":
                # The parent reads that reply, as an inbox read drains its entry.
                taken = session_inbox.get_nowait()
                subagent_work.unregister_subagent_work(
                    child_id, work_id=taken["work_id"], remember_drained_delivery=True
                )
            if mode == "nested-parent-away":
                # The parent, itself a sub-agent, has no inbox here: the retry stays refused.
                subagent_work._session_inboxes_ref.pop(parent_id)
                server_client.sessions[parent_id] = {"parent_session_id": "a" * 32}
                away = await client.post(f"/v1/sessions/{child_id}/events", json=report)
                assert away.status_code == 503, away.text
                assert away.json()["reason"] == "missing_work_entry"
                subagent_work._session_inboxes_ref[parent_id] = session_inbox
            if interrupted:
                # The parent interrupts the message's turn, arming its cancellation fallback.
                stop = await client.post(
                    f"/v1/sessions/{child_id}/events", json={"type": "interrupt"}
                )
                assert stop.status_code == 204, stop.text
            server_client.wakes_down = mode == "retry-wake-lost"
            cap = subagent_work.INBOX_CAP
            if recovered:
                # The inbox is full, so the retry's own entry pushes that unread reply out.
                monkeypatch.setattr(subagent_work, "INBOX_CAP", 1)
            retried = await client.post(f"/v1/sessions/{child_id}/events", json=report)
            if recovered:
                monkeypatch.setattr(subagent_work, "INBOX_CAP", cap)
                assert dispatch is not None and subagent_work.get_subagent_work(child_id) is None
                # Recovery's first read fails, and the child's next turn, untracked, is refused.
                server_client.drop_next_get = True
                await app.state.recover_undrained_subagent_results(parent_id)
                assert parent_id not in subagent_work._subagent_recovery_done
                server_client.drop_next_get = True
                turn_3 = {"response_id": "codex_turn_3", "report_id": "codex_turn_3"}
                data = {"status": "idle", **turn_3}
                if later_output is not None:
                    data["output"] = later_output
                later = await client.post(
                    f"/v1/sessions/{child_id}/events", json={**report, "data": data}
                )
                assert later.status_code == 503, later.text
                # Recovery rebuilds the stamped dispatch from that turn's reply.
                labels = {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: dispatch.work_id}
                child = {"id": child_id, "current_task_status": "completed", "labels": labels}
                server_client.sessions[f"{parent_id}/child_sessions"] = {"data": [child]}
                text = [{"type": "output_text", "text": "LATER"}] if later_output else []
                reply = {"type": "message", "role": "assistant", "content": text}
                reply["response_id"] = transcript_turn
                server_client.sessions[f"{child_id}/items"] = {"data": [reply]}
                await app.state.recover_undrained_subagent_results(parent_id)
            if mode == "retry-wake-lost":
                # Every wake for the retry fails; the reconnect announces it, the dispatch running.
                await poll_until_async(lambda: server_client.failed_wakes == 3, timeout_s=5.0)
                server_client.wakes_down = False
                await app.state.catch_up_scan()
                await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
                assert dispatch is not None and dispatch.status == "running"
            if mode == "failure-after-retry":
                # The turn then fails, each report posted again, its acknowledgement lost.
                for output, status in (("BOOM", "failed"), ("BOOM", "failed"), ("DONE", "idle")):
                    await post(output, 1, status)
                assert dispatch is not None and dispatch.status == "running"
                receipts: list[str] = []

                async def record(request: httpx.Request) -> httpx.Response:
                    if request.method == "PATCH":
                        receipts.append(request.content.decode())
                    return httpx.Response(200, json={"result": "POLICY_ACTION_UNSPECIFIED"})

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(record), base_url="http://server"
                ) as reader:
                    read = await tool_dispatch.execute_tool(
                        tool_name="sys_read_inbox",
                        arguments="{}",
                        server_client=reader,
                        conversation_id=parent_id,
                        session_inbox=session_inbox,
                    )
                assert read.count("DONE") == read.count("BOOM") == 1 and receipts == []
            # Each retry is then posted again, its acknowledgement lost.
            for data in [*others, first, *others] if interrupted else []:
                again = await client.post(
                    f"/v1/sessions/{child_id}/events", json={**report, "data": data}
                )
                assert again.status_code == 204, again.text
            if interrupted:
                # Each retry took an entry of its own; the fallback still settles the dispatch.
                await poll_until_async(
                    lambda: dispatch is not None and dispatch.status == "cancelled", timeout_s=5.0
                )
            if mode in (
                "message-first",
                "failure-after-retry",
                "nested-parent-away",
                "retry-wake-lost",
            ):
                await post("NEXT", 2)
            if not messaged and not during_send:
                dispatch = subagent_work.get_subagent_work(child_id)
            if mode == "ended-turn-retried":
                # Runner state is lost again; the ended turn's refused retry records no refusal,
                # so once the parent drains a message's reply its next retry delivers nothing.
                subagent_work.unregister_subagent_work(child_id)
                server_client.drop_next_get = True
                again = await client.post(f"/v1/sessions/{child_id}/events", json=report)
                assert again.status_code == 503, again.text
                await message_child()
                await post("NEXT", 2)
                for item in [session_inbox.get_nowait() for _ in range(2)]:
                    subagent_work.unregister_subagent_work(
                        child_id, work_id=item["work_id"], remember_drained_delivery=True
                    )
                await post("DONE", 1)
            if mode == "report-refused":
                # The parent drains both replies; a runner restarted then re-queues neither.
                assert dispatch is not None
                labels = {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: dispatch.work_id}

                async def server(request: httpx.Request) -> httpx.Response:
                    if request.method == "PATCH":
                        labels.update(json.loads(request.content)["labels"])
                    return httpx.Response(200, json={"result": "POLICY_ACTION_UNSPECIFIED"})

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(server), base_url="http://server"
                ) as drain:
                    drained = await tool_dispatch.execute_tool(
                        tool_name="sys_read_inbox",
                        arguments="{}",
                        server_client=drain,
                        conversation_id=parent_id,
                        session_inbox=session_inbox,
                    )
                assert "returned: NEXT" in drained and "returned: DONE" in drained
                assert labels[subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY] == dispatch.work_id
                child = {"id": child_id, "current_task_status": "completed", "labels": labels}
                server_client.sessions[f"{parent_id}/child_sessions"] = {"data": [child]}
                server_client.drop_next_get = False
                subagent_work._drained_delivered_subagent_children.discard(child_id)
                subagent_work._subagent_recovery_done.discard(parent_id)
                await app.state.recover_undrained_subagent_results(parent_id)
                assert parent_id in subagent_work._subagent_recovery_done and session_inbox.empty()
            if messaged:
                fresh = await message_child()
                assert fresh is not dispatch and fresh.status == "running"
                if recovered:
                    # That turn's retry delivers no more, unless recovery read another turn,
                    # and leaves the new dispatch to its turn.
                    await post(later_output, 3)
                    assert fresh.status == "running"
            if mode == "report-refused":
                # The message's turn retried leaves the next dispatch to its own turn.
                await post("NEXT", 2)
                await post("LATER", 3)
        finally:
            await client.delete(f"/v1/sessions/{child_id}")
            subagent_work.unregister_child_session(child_id)
            subagent_work._session_inboxes_ref.pop(parent_id, None)
            subagent_work._subagent_recovery_done.discard(parent_id)

    assert resp.status_code == 503, resp.text
    assert resp.json()["reason"] == "missing_work_entry"
    assert retried.status_code == 204, retried.text
    # Each dispatch holds its own turn's output, never the earlier turn's.
    assert dispatch is not None and dispatch.delivered
    settled = ("completed", (next_output or "") if messaged else "DONE")
    assert (dispatch.status, dispatch.output) == (("cancelled", None) if interrupted else settled)
    delivered = [session_inbox.get_nowait()["output"] for _ in range(session_inbox.qsize())]
    assert (
        delivered
        == {
            "retry": ["DONE"],
            "message-first": ["DONE", "NEXT"],
            "failure-after-retry": ["NEXT"],
            "report-refused": ["LATER"],
            "report-refused-same-text": ["DONE", "DONE"],
            "report-refused-no-output": ["", "Error: native sub-agent turn failed"],
            "report-during-send": ["DONE"],
            "drained-before-retry": ["DONE"],
            "nested-parent-away": ["DONE", "NEXT"],
            "ended-turn-retried": [],
            "interrupted-before-retry": ["DONE", "FAILED", "OUTCOME", ""],
            "retry-wake-lost": ["DONE", "NEXT"],
            "recovered-before-retry": ["DONE", "LATER"],
            "recovered-other-turn": ["DONE", "LATER", "LATER"],
            "recovered-textless": ["DONE", ""],
        }[mode]
    )
    assert taken is None or taken["output"] == "NEXT"
    stamp = (f"/v1/sessions/{child_id}", {"include_usage": "false"})
    single = during_send or mode == "ended-turn-retried"
    assert server_client.patched == [stamp] * (2 if messaged else int(single))


def test_refusals_and_takes_keep_the_last_eight_and_leave_with_the_child() -> None:
    """A child's refused reports and their takers keep its last eight, a ninth evicting the
    first, and are dropped with the child, so a child registered again starts with none."""
    child_id = "2c3d4e5f60718293a4b5c6d7e8f90a1b"

    def register() -> None:
        subagent_work.register_child_session(
            child_id, parent_session_id="f" * 32, title="worker", tool="worker", session_name="w"
        )

    register()
    try:
        for n in range(9):
            subagent_work.note_message_report_refused(child_id, f"hook:{n}", None)
            subagent_work.note_report_taken(child_id, ("report", f"hook:{n}"), f"work_{n}")
        kept = [subagent_work.refused_report_pending(child_id, f"hook:{n}") for n in (0, 1, 8)]
        taken = [subagent_work.report_taken_by(child_id, f"hook:{n}", None) for n in (0, 1, 8)]
        assert (kept, taken) == ([False, True, True], [None, "work_1", "work_8"])
        subagent_work.unregister_child_session(child_id)
        register()
        subagent_work.note_message_report_refused(child_id, "hook:9", None)
        assert not subagent_work.refused_report_pending(child_id, "hook:8")
        assert subagent_work.report_taken_by(child_id, "hook:8", None) is None
    finally:
        subagent_work.unregister_child_session(child_id)


@pytest.mark.asyncio
async def test_unretried_report_without_work_entry_leaves_next_message_tracked() -> None:
    """An in-process turn end no dispatch takes is never retried, so the next message to
    the child still tracks its turn, as on main, though it names no turn."""
    parent_id = "5b4a39281706f5e4d3c2b1a09f8e7d6c"
    child_id = "c6d7e8f90a1b2c3d4e5f60718293a4b5"
    server_client = _MessageAckingWakeRecordingServerClient(parent_id)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )
    subagent_work.register_child_session(
        child_id, parent_session_id=parent_id, title="worker", tool="worker", session_name="w"
    )
    try:
        # As the launch reaper reports in process, with no turn.
        ack = app.state.mark_subagent_terminal_and_wake(
            child_id, status="completed", output="DONE"
        )
        sent = await tool_dispatch.execute_tool(
            tool_name="sys_session_message",
            arguments=json.dumps({"session_id": child_id, "message": "Next."}),
            server_client=server_client,  # type: ignore[arg-type]
            conversation_id=parent_id,
        )
        fresh = subagent_work.get_subagent_work(child_id)
    finally:
        subagent_work.unregister_child_session(child_id)
        subagent_work.unregister_subagent_work(child_id)

    assert ack.entry is None and not ack.delivered
    assert json.loads(sent) == {"queued": True}
    assert fresh is not None and fresh.status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "turn-less-retries",
        "turn-less-send",
        "no-report-id",
        "late-retries",
        "message-during-read",
    ],
)
async def test_refused_reports_without_turns_are_told_apart_by_report_id(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A message beside a refused claude-native Stop report, which names no turn the runner
    can match, tracks its turn, as on main: the report's id tells its retry from that turn's
    report. Each refused report's retry delivers its own result, once though its
    acknowledgement is lost or it comes minutes later, and never a newer dispatch's result in
    its place, nor that result again once the parent's inbox returns. Two turns that reply
    alike, read in between, each deliver once. A dispatch a message registers while the retry
    reads the child is left to that message. Reports with no id, from an older forwarder, are
    handled as on main."""
    parent_id = "7e6d5c4b3a291807f6e5d4c3b2a19087"
    child_id = "0918a7b6c5d4e3f2a1b0c9d8e7f6a5b4"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _MessageAckingWakeRecordingServerClient(parent_id)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_child_session(
        child_id, parent_session_id=parent_id, title="worker", tool="worker", session_name="w"
    )

    def turn_report(output: str, turn: int) -> dict[str, Any]:
        # As the Stop hook posts it, the turn's response id one only claude-native reads.
        data = {"status": "idle", "output": output, "turn_completed": True}
        data["response_id"] = f"{_CLAUDE_TURN[:-1]}{turn}"
        if mode != "no-report-id":
            data["report_id"] = f"hook:{turn}:{turn * 420}:1798000000.{turn}"
        return {"type": "external_session_status", "data": data}

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": child_id,
                "agent_id": "6eadea15d6e06f43d026b25b656a73ec",
                "sub_agent_name": "worker",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        server_client.sessions[child_id] = {"parent_session_id": parent_id}
        try:

            async def message_child() -> subagent_work._SubagentWorkEntry:
                sent = await tool_dispatch.execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": child_id, "message": "Next."}),
                    server_client=server_client,  # type: ignore[arg-type]
                    conversation_id=parent_id,
                )
                assert json.loads(sent) == {"queued": True}
                tracked = subagent_work.get_subagent_work(child_id)
                assert tracked is not None and tracked.status == "running"
                return tracked

            async def post_report(output: str, turn: int, *, readable: bool) -> int:
                # Unless the child's session can be read, a report no dispatch takes is refused.
                server_client.drop_next_get = not readable
                resp = await client.post(
                    f"/v1/sessions/{child_id}/events", json=turn_report(output, turn)
                )
                return resp.status_code

            assert await post_report("T1_OUT", 1, readable=False) == 503
            if mode == "turn-less-send":
                # A by-id send's dispatch is settled by the child's next report, and the refused
                # one's retry gets its own entry.
                server_client.sessions[child_id]["title"] = "worker:w"
                sent = await tool_dispatch.execute_tool(
                    tool_name="sys_session_send",
                    arguments=json.dumps({"session_id": child_id, "args": "Also."}),
                    server_client=server_client,  # type: ignore[arg-type]
                    conversation_id=parent_id,
                )
                assert "error" not in json.loads(sent), sent
                dispatch = subagent_work.get_subagent_work(child_id)
                assert dispatch is not None and dispatch.status in ("launching", "running")
                # It settles while the parent's inbox is away; the inbox's return hands it over,
                # and the forwarder's retry of that report delivers nothing more.
                subagent_work._session_inboxes_ref.pop(parent_id)
                assert await post_report("T2_OUT", 2, readable=True) == 503
                subagent_work._session_inboxes_ref[parent_id] = session_inbox
                await app.state.recover_undrained_subagent_results(parent_id)
                assert await post_report("T2_OUT", 2, readable=False) == 204
                assert await post_report("T1_OUT", 1, readable=True) == 204
            elif mode == "message-during-read":
                # The retry's read of the child stalls while the message registers a dispatch.
                server_client.hold_path = f"/v1/sessions/{child_id}"
                retry = asyncio.create_task(post_report("T1_OUT", 1, readable=True))
                await server_client.get_held.wait()
                dispatch = await message_child()
                server_client.release_get.set()
                assert await retry == 204
                assert subagent_work.get_subagent_work(child_id) is dispatch
            else:
                dispatch = await message_child()
                if mode == "late-retries":
                    clock = time.monotonic
                    late = {**vars(time), "monotonic": lambda: clock() + 301}
                    monkeypatch.setattr(subagent_work, "time", types.SimpleNamespace(**late))
                # The retry, posted again as its acknowledgement is lost, delivers on an entry
                # of its own. With no report id it settles the message's dispatch instead, and
                # that turn's report is then dropped, as on main.
                for _ in range(2):
                    assert await post_report("T1_OUT", 1, readable=True) == 204
                assert await post_report("SAME", 2, readable=True) == 204
            if mode == "turn-less-retries":
                # The parent reads both results, then the next message's turn replies alike.
                def allow(_: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, json={"result": "POLICY_ACTION_UNSPECIFIED"})

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(allow), base_url="http://server"
                ) as reader:
                    read = await tool_dispatch.execute_tool(
                        tool_name="sys_read_inbox",
                        arguments="{}",
                        server_client=reader,
                        conversation_id=parent_id,
                        session_inbox=session_inbox,
                    )
                assert read.count("returned: T1_OUT") == read.count("returned: SAME") == 1
                second = await message_child()
                assert second is not dispatch
                # Each reply is posted again, its acknowledgement lost: neither delivers more,
                # nor settles the other's dispatch.
                for turn in (2, 3, 3, 2):
                    assert await post_report("SAME", turn, readable=True) == 204
                assert (second.status, second.output) == ("completed", "SAME")
        finally:
            await client.delete(f"/v1/sessions/{child_id}")
            subagent_work.unregister_child_session(child_id)
            subagent_work._session_inboxes_ref.pop(parent_id, None)
            subagent_work._subagent_recovery_done.discard(parent_id)

    # A dispatch holds its own turn's output, but for a report with no id, as on main.
    assert (dispatch.status, dispatch.output) == {
        "turn-less-retries": ("completed", "SAME"),
        "turn-less-send": ("completed", "T2_OUT"),
        "no-report-id": ("completed", "T1_OUT"),
        "late-retries": ("completed", "SAME"),
        "message-during-read": ("running", None),
    }[mode]
    delivered = [
        (item["status"], item["output"])
        for item in [session_inbox.get_nowait() for _ in range(session_inbox.qsize())]
    ]
    assert (
        delivered
        == {
            "turn-less-retries": [("completed", "SAME")],
            "turn-less-send": [("completed", "T2_OUT"), ("completed", "T1_OUT")],
            "no-report-id": [("completed", "T1_OUT")],
            "late-retries": [("completed", "T1_OUT"), ("completed", "SAME")],
            "message-during-read": [("completed", "T1_OUT")],
        }[mode]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["unread", "read", "during-retry", "interrupted-during-retry"])
@pytest.mark.parametrize(
    "forwarder", ["codex", "claude-stop", "claude-stop-outcome", "claude-stop-failure"]
)
async def test_refused_report_recovery_delivered_reaches_the_parent_once(
    monkeypatch: pytest.MonkeyPatch, forwarder: str, when: str
) -> None:
    """A refused report whose turn parent recovery then delivers from the child's transcript
    reaches the parent once, its retry answered whether that result was read or not, or
    recovery ran while the retry read the child: a report naming a codex turn by that turn,
    any other by the dispatch recovery rebuilt, as on main. A newer dispatch interrupted
    during that read keeps its pending interrupt and receives the fallback cancellation."""
    parent_id = "5d4c3b2a1908f7e6d5c4b3a291807f6e"
    child_id = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    # Each forwarder's turn-end report as the runner gets it, with the output the server adds.
    hook = {"response_id": _CLAUDE_TURN, "report_id": "hook:1:420:1798000000.1"}
    data = {
        "codex": {"status": "idle", "response_id": "codex_turn_1", "report_id": "codex_turn_1"},
        "claude-stop": {"status": "idle", "turn_completed": True, **hook},
        "claude-stop-outcome": {"status": "idle", "turn_outcome": "completed", **hook},
        "claude-stop-failure": {"status": "failed", **hook},
    }[forwarder]
    report = {"type": "external_session_status", "data": {**data, "output": "DONE"}}
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _MessageAckingWakeRecordingServerClient(parent_id)
    interrupted = when == "interrupted-during-retry"
    # Kiro's Escape arms the shared native cancellation fallback.
    worker, tree = _harness_spec("kiro-native"), _harness_spec("claude-sdk")
    worker.name, tree.sub_agents = "worker", [worker]
    resolver = await _spec_resolver_returning(tree) if interrupted else None
    if interrupted:
        monkeypatch.setattr(kiro_native_bridge, "inject_interrupt", lambda *_, **__: None)
        monkeypatch.setattr(native_interrupt, "_NATIVE_INTERRUPT_CANCEL_GRACE_S", 0.5)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
        spec_resolver=resolver,
    )
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_child_session(
        child_id, parent_session_id=parent_id, title="worker", tool="worker", session_name="w"
    )
    read = ""
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": child_id,
                "agent_id": "6eadea15d6e06f43d026b25b656a73ec",
                "sub_agent_name": "worker",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        server_client.sessions[child_id] = {"parent_session_id": parent_id}
        try:
            server_client.drop_next_get = True
            refused = await client.post(f"/v1/sessions/{child_id}/events", json=report)
            assert refused.status_code == 503
            # The child's durable dispatch, rebuilt from the server with its turn's result.
            labels = {subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: "dispatch_1"}
            child: dict[str, Any] = {"id": child_id, "labels": labels}
            # During the race recovery must read the named transcript response, including
            # when the hook's retry reports failure after that completed response.
            if data["status"] == "failed" and not interrupted:
                child.update(current_task_status="failed", last_task_error={"message": "DONE"})
            else:
                child["current_task_status"] = "completed"
            text = {"type": "output_text", "text": "DONE"}
            reply = {"type": "message", "role": "assistant", "content": [text]}
            # Each names the turn on its items as on its report; only codex's id is one the
            # runner can match.
            reply["response_id"] = data["response_id"]
            server_client.sessions[f"{parent_id}/child_sessions"] = {"data": [child]}
            server_client.sessions[f"{child_id}/items"] = {"data": [reply]}
            retry = None
            if when in ("during-retry", "interrupted-during-retry"):
                # The retry's read of the child stalls while recovery runs.
                server_client.hold_path = f"/v1/sessions/{child_id}"
                retry = asyncio.create_task(
                    client.post(f"/v1/sessions/{child_id}/events", json=report)
                )
                await server_client.get_held.wait()
            await app.state.recover_undrained_subagent_results(parent_id)
            if interrupted:
                assert (
                    subagent_work.report_taken_by(child_id, data["report_id"], data["response_id"])
                    == "dispatch_1"
                )
                # A later message registers a dispatch after recovery takes the old report.
                sent = await tool_dispatch.execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": child_id, "message": "Next."}),
                    server_client=server_client,  # type: ignore[arg-type]
                    conversation_id=parent_id,
                )
                assert json.loads(sent) == {"queued": True}
                dispatch = subagent_work.get_subagent_work(child_id)
                assert dispatch is not None and dispatch.status == "running"
                stop = await client.post(
                    f"/v1/sessions/{child_id}/events", json={"type": "interrupt"}
                )
                assert stop.status_code == 204, stop.text
                assert dispatch.status == "running"
            server_client.release_get.set()
            if when == "read":

                def allow(_: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, json={"result": "POLICY_ACTION_UNSPECIFIED"})

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(allow), base_url="http://server"
                ) as reader:
                    read = await tool_dispatch.execute_tool(
                        tool_name="sys_read_inbox",
                        arguments="{}",
                        server_client=reader,
                        conversation_id=parent_id,
                        session_inbox=session_inbox,
                    )
            retried = await (retry or client.post(f"/v1/sessions/{child_id}/events", json=report))
            assert retried.status_code == 204, retried.text
            if interrupted:
                assert subagent_work.get_subagent_work(child_id) is dispatch
                assert dispatch.status == "running"
                await poll_until_async(lambda: dispatch.status == "cancelled", timeout_s=5.0)
        finally:
            await client.delete(f"/v1/sessions/{child_id}")
            subagent_work.unregister_child_session(child_id)
            subagent_work._session_inboxes_ref.pop(parent_id, None)
            subagent_work._subagent_recovery_done.discard(parent_id)

    unread = [session_inbox.get_nowait() for _ in range(session_inbox.qsize())]
    if interrupted:
        cancelled = [item for item in unread if item["work_id"] == dispatch.work_id]
        assert len(cancelled) == 1
        assert cancelled[0]["status"] == "cancelled"
    assert read.count("DONE") + sum(item["output"] == "DONE" for item in unread) == 1


@pytest.mark.asyncio
async def test_repeated_idle_status_wakes_parent_only_once() -> None:
    """
    Re-posting a child's idle status wakes the parent only once.

    The wake gate fires on the not-delivered → delivered transition. A second
    ``external_session_status: idle`` for an already-terminal child must NOT
    re-deliver or re-wake — this is what keeps a parallel fan-out (or a
    forwarder that re-sends idle) from triggering a wake storm.
    """

    parent_id = "f42f428f0217c078c09803aea44cd57b"
    child_id = "e63625ecd31e483b65e5333e6195cc13"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="phase-a",
    )

    idle_event = {
        "type": "external_session_status",
        "data": {"status": "idle", "output": "DONE"},
    }
    try:
        async with _runner_client(app) as client:
            resp1 = await client.post(f"/v1/sessions/{child_id}/events", json=idle_event)
            assert resp1.status_code == 204, resp1.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()

            resp2 = await client.post(f"/v1/sessions/{child_id}/events", json=idle_event)
            assert resp2.status_code == 204, resp2.text
            # Give a (wrongly) re-scheduled wake a chance to land before asserting.
            for _ in range(5):
                await asyncio.sleep(0)
    finally:
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # One delivery, one wake — the second idle was a no-op. A count of 2 would
    # mean the already-delivered gate regressed and re-marking re-wakes.
    assert session_inbox.qsize() == 1, (
        f"Expected one inbox item after two idle posts, got {session_inbox.qsize()}."
    )
    assert len(server_client.wake_posts) == 1, (
        f"Expected one wake POST after two idle posts, got {len(server_client.wake_posts)}."
    )


@pytest.mark.asyncio
async def test_delete_session_clears_pending_subagent_wake() -> None:
    """
    Deleting a parent clears its outstanding sub-agent wake debounce.

    A wake POST remains pending until the parent starts a turn. If the parent
    session is deleted before consuming that wake, the debounce entry must go
    away too; otherwise a later session reusing the same id can receive a child
    result in its inbox but never get the wake notice that tells it to drain.
    """

    parent_id = "514616cf803ec0ca696db4cdf75be6f6"
    first_child_id = "7cb2d00b228b559198a369204d1e1ffd"
    second_child_id = "06e5e6cd8edde087a16afcd0aa6a37f8"
    first_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    second_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    try:
        async with _runner_client(app) as client:
            create_resp = await client.post(
                "/v1/sessions",
                json={"session_id": parent_id, "agent_id": "727cdb9ef83160bc29658b70782734ac"},
            )
            assert create_resp.status_code == 201, create_resp.text

            subagent_work._session_inboxes_ref[parent_id] = first_inbox
            subagent_work.register_subagent_work(
                parent_session_id=parent_id,
                child_session_id=first_child_id,
                agent="worker",
                title="before-delete",
            )
            first_resp = await client.post(
                f"/v1/sessions/{first_child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "BEFORE_DELETE"},
                },
            )
            assert first_resp.status_code == 204, first_resp.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            assert len(server_client.wake_posts) == 1

            delete_resp = await client.delete(f"/v1/sessions/{parent_id}")
            assert delete_resp.status_code == 200, delete_resp.text
            server_client.wake_seen.clear()

            subagent_work._session_inboxes_ref[parent_id] = second_inbox
            subagent_work.register_subagent_work(
                parent_session_id=parent_id,
                child_session_id=second_child_id,
                agent="worker",
                title="after-delete",
            )
            second_resp = await client.post(
                f"/v1/sessions/{second_child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "AFTER_DELETE"},
                },
            )
            assert second_resp.status_code == 204, second_resp.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
    finally:
        subagent_work.unregister_subagent_work(first_child_id)
        subagent_work.unregister_subagent_work(second_child_id)
        subagent_work.unregister_subagent_work_for_session(parent_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert first_inbox.qsize() == 1
    assert second_inbox.qsize() == 1
    assert len(server_client.wake_posts) == 2, (
        f"Expected a fresh wake after deleting and reusing the parent id, got "
        f"{len(server_client.wake_posts)} wake posts."
    )
    followup_text = server_client.wake_posts[1]["data"]["content"][0]["text"]
    assert "sub-agent worker/after-delete finished (completed)" in followup_text


class _MessageAckingWakeRecordingServerClient(_WakeRecordingServerClient):
    """Acknowledges peer messages as queued and records label writes, else records wakes."""

    def __init__(self, parent_id: str) -> None:
        """
        :param parent_id: Parent session whose ``/events`` POSTs to capture.
        """
        super().__init__(parent_id)
        self.patched: list[tuple[str, Any]] = []
        # When set, the next message waits for it and is then refused, or accepted.
        self.refuse_after: asyncio.Event | None = None
        self.accept_after: asyncio.Event | None = None
        self.message_held = asyncio.Event()
        # Session snapshots by id, as a by-id send reads its target.
        self.sessions: dict[str, dict[str, Any]] = {}
        # When set, the next message is rate limited once before it is queued.
        self.throttle_next = False
        # When set, the next message gets this answer instead of a plain queued one.
        self.next_answer: dict[str, Any] | None = None
        # When set, the next session read fails in transport, as a dropped connection does.
        self.drop_next_get = False
        # When set, the next read of this path stalls until release_get is set.
        self.hold_path: str | None = None
        self.release_get = asyncio.Event()
        self.get_held = asyncio.Event()
        # While set, every wake POST fails in transport, as when the server is unreachable.
        self.wakes_down = False
        self.failed_wakes = 0

    async def get(self, url: str, **kwargs: Any) -> Any:
        """Serve a known session's snapshot, else answer like the base.

        :param url: Request URL, e.g. ``"/v1/sessions/<id>"``.
        :param kwargs: Request kwargs.
        :returns: The snapshot, else the base response.
        """
        if url == self.hold_path:
            self.hold_path = None
            self.get_held.set()
            await self.release_get.wait()
        if self.drop_next_get:
            self.drop_next_get = False
            raise httpx.ConnectError("Connection dropped.")
        snapshot = self.sessions.get(url.removeprefix("/v1/sessions/"))
        if snapshot is not None:
            return httpx.Response(200, json=snapshot)
        return await super().get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        """Queue a message to another session, else record wakes like the base.

        :param url: Request URL, e.g. ``"/v1/sessions/<id>/events"``.
        :param kwargs: Request kwargs.
        :returns: A queued acknowledgement for another session, else the base response.
        """
        if url == self._parent_events_path and self.wakes_down:
            self.failed_wakes += 1
            raise httpx.ConnectError("Server unreachable.")
        if url.endswith("/events") and url != self._parent_events_path:
            if self.throttle_next:
                self.throttle_next = False
                request = httpx.Request("POST", f"http://server{url}")
                return httpx.Response(429, headers={"Retry-After": "1"}, request=request)
            if self.next_answer is not None:
                answer, self.next_answer = self.next_answer, None
                return httpx.Response(202, json=answer)
            release, refused = self.refuse_after or self.accept_after, self.refuse_after
            self.refuse_after = self.accept_after = None
            if release is not None:
                self.message_held.set()
                await release.wait()
            if refused is not None:
                return httpx.Response(400, json={"error": {"message": "Not accepted."}})
            return httpx.Response(202, json={"queued": True})
        return await super().post(url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> Any:
        """Record a label write's path and query, then answer like the base.

        :param url: Request URL, e.g. ``"/v1/sessions/<id>"``.
        :param kwargs: Request kwargs.
        :returns: The base response.
        """
        self.patched.append((url, kwargs.get("params")))
        return await super().patch(url, **kwargs)


class _ChildTurnHarnessClient(_BlockingHarnessClient):
    """Streams one child's turn from its own frames and gate, else blocks like the base."""

    def __init__(
        self,
        sse_frames: list[str],
        gate: asyncio.Event,
        *,
        child_id: str,
        child_frames: list[str],
        child_gate: asyncio.Event,
    ) -> None:
        """
        :param sse_frames: Frames of every other session's turn.
        :param gate: Releases every other session's turn after its first frame.
        :param child_id: Child session whose turn streams ``child_frames``.
        :param child_frames: Frames of that child's turn.
        :param child_gate: Releases that child's turn after its first frame.
        """
        super().__init__(sse_frames, gate)
        self._child_path = f"/v1/sessions/{child_id}/events"
        self._child = _BlockingHarnessClient(child_frames, child_gate)

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        """Stream the child's turn from its own script, else like the base."""
        if url == self._child_path:
            return self._child.stream(method, url, json=json, timeout=timeout)
        return super().stream(method, url, json=json, timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "second-child",
        "message-to-own-child",
        "message-to-busy-child",
        "message-to-undelivered-child",
        "message-to-waiting-child",
        "running-turn-ends-during-message",
        "message-turn-ends-before-registering",
        "repeat-report-during-message",
        "running-before-repeat-report",
        "repeated-report-two-messages",
        "repeated-report-live-dispatch",
        "stale-turn-replayed-during-message",
        "failure-replaces-held-completion",
        "failure-after-delivered-completion",
        "first-report-retried-after-message",
        "failure-after-replayed-reply",
        "message-turn-ends-unidentified",
        "message-beside-refused-message",
        "send-beside-refused-message",
        "refused-message",
        "unconfirmed-message",
        "rejected-message",
        "message-turn-ends-before-registering-after-interrupt",
        "rejected-message-after-interrupt",
    ],
)
async def test_subagent_completion_during_parent_wake_turn_posts_followup_wake(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A child finishing during the parent's wake turn posts the next wake.

    The first child completion posts a wake and marks wake debounce. Once
    the parent starts processing that wake notice, the debounce must be
    considered consumed. A second child completion that lands while the parent
    turn is still active should therefore enqueue a follow-up wake rather than
    leaving the result stranded until a human sends another message. The second
    completion is another child's, or the same child's next turn after the parent
    continued it with ``sys_session_message``; a message to a session that is not
    the parent's child opens no dispatch. A message while another sender's turn runs
    in the child tracks it as running, which the launch reaper leaves; one to a child
    whose result is not yet in the inbox keeps that result, and one to a child with a
    live dispatch joins it. A turn that ends before the accepted message registers
    reaches the parent once, as the message's reply, and leaves no running dispatch;
    a repeat of the delivered turn's report during the send is never taken as that
    reply, nor is a repeat of the new turn's own report, beside a second message or once
    delivered to a live dispatch, nor a stale replay of an ended turn. The turn's later
    failure replaces a held completion, or drops it once delivered on its own, as on main,
    and still reaches the dispatch its replayed completion settled. A retried report of a
    turn that ended before the message's dispatch registered never settles that dispatch.
    A message during which a report arrives that it doesn't keep is not tracked, as on
    main: the running turn ending, which may have taken the message, or a native report
    naming no response id, which can't be told from a repeat. A refused message changes
    nothing, beside another message or ``sys_session_send`` or alone, and a report it held
    stays dropped; an unconfirmed or rejected one tracks no turn. After an interrupt, only
    an accepted message reopens the parent to wakes, including one its reply already held.
    """

    followup = scenario.removesuffix("-after-interrupt")
    after_interrupt = followup != scenario
    parent_id = "44026e683bcf8dd047e509d974196bf9"
    first_child_id = "1a9cf84a190d53d5e9b6ec4e9c534f31"
    second_child_id = "e3099fa95ced5bb8786b79a131429c78"
    other_id = "5c1d0e2f3a4b5c6d7e8f9a0b1c2d3e4f"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _MessageAckingWakeRecordingServerClient(parent_id)
    gate = asyncio.Event()
    held_release = asyncio.Event()
    child_gate = asyncio.Event()
    harness_client = _ChildTurnHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_wake_turn"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_wake_turn"}}),
        ],
        gate,
        child_id=first_child_id,
        child_frames=[
            _sse({"type": "response.created", "response": {"id": "resp_child_turn"}}),
            _sse({"type": "response.output_text.delta", "delta": "SECOND_DONE"}),
            _sse({"type": "response.completed", "response": {"id": "resp_child_turn"}}),
        ],
        child_gate=child_gate,
    )
    pm = _FakeProcessManager(harness_client)  # type: ignore[arg-type]
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    # As sys_session_create and its first send leave a child.
    subagent_work.register_child_session(
        first_child_id,
        parent_session_id=parent_id,
        title="initial",
        tool="codex",
        session_name="initial",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=first_child_id,
        agent="codex",
        title="initial",
    )
    finished_child_id = second_child_id if followup == "second-child" else first_child_id

    try:
        async with _runner_client(app) as client:

            async def post_child_status(data: dict[str, Any]) -> None:
                resp = await client.post(
                    f"/v1/sessions/{first_child_id}/events",
                    json={"type": "external_session_status", "data": data},
                )
                assert resp.status_code == 204, resp.text

            # In these rows the first turn is a native one that failed.
            failed_first = (
                "stale-turn-replayed-during-message",
                "failure-replaces-held-completion",
            )
            stale = {"status": "failed", "output": "FIRST_DONE", "response_id": "codex_turn_1"}
            late_failure = (
                "failure-replaces-held-completion",
                "failure-after-delivered-completion",
            )

            retried = "first-report-retried-after-message"
            first_report = (
                stale
                if followup in failed_first
                else {**stale, "status": "idle"}
                if followup == retried
                else {"status": "idle", "output": "FIRST_DONE"}
            )

            async def finish_first_turn(_delay: float = 0.0) -> None:
                if "response_id" in first_report:
                    await post_child_status({**first_report, "status": "running"})
                await post_child_status(first_report)

            async def send_message(target: str, text: str) -> dict[str, Any]:
                sent = await tool_dispatch.execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": target, "message": text}),
                    server_client=server_client,  # type: ignore[arg-type]
                    conversation_id=parent_id,
                )
                return json.loads(sent)

            if followup == "running-turn-ends-during-message":
                # The parent's message to the running first turn is rate limited, and that
                # turn ends, its result reaching the inbox, before the retry is accepted.
                # The turn may have taken the message, so no later report is due.
                await post_child_status({"status": "running"})
                monkeypatch.setattr(http_retry, "_sleep", finish_first_turn)
                server_client.throttle_next = True
                assert await send_message(first_child_id, "Next.") == {"queued": True}
            else:
                await finish_first_turn()
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            assert len(server_client.wake_posts) == 1
            server_client.wake_seen.clear()

            parent_resp = await client.post(
                f"/v1/sessions/{parent_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "3006a2a399391aa72a65a507ff92dae3",
                    "model": "test-agent",
                    "harness": "openai-agents",
                    "content": [{"type": "input_text", "text": "wake notice"}],
                },
            )
            assert parent_resp.status_code == 202, parent_resp.text
            await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5.0)
            assert harness_client.posted_bodies, "parent wake turn must reach the harness"
            if after_interrupt:
                subagent_work.fence_subagent_wakes(parent_id)

            async def hold_next_message(*, refuse: bool) -> asyncio.Future[dict[str, Any]]:
                # The next message waits for ``held_release``, then is refused or accepted.
                if refuse:
                    server_client.refuse_after = held_release
                else:
                    server_client.accept_after = held_release
                held = asyncio.ensure_future(send_message(first_child_id, "Wait."))
                await asyncio.wait_for(server_client.message_held.wait(), timeout=5.0)
                return held

            if followup == "second-child":
                subagent_work.register_subagent_work(
                    parent_session_id=parent_id,
                    child_session_id=second_child_id,
                    agent="codex",
                    title="followup",
                )
            elif followup != "running-turn-ends-during-message":
                targets = [other_id, first_child_id]
                if followup == "message-to-undelivered-child":
                    # A continued turn's result is held for the parent, its inbox away.
                    subagent_work.register_subagent_work(
                        parent_session_id=parent_id,
                        child_session_id=first_child_id,
                        agent="codex",
                        title="initial",
                    )
                    subagent_work._session_inboxes_ref.pop(parent_id)
                    held = await client.post(
                        f"/v1/sessions/{first_child_id}/events",
                        json={
                            "type": "external_session_status",
                            "data": {"status": "idle", "output": "SECOND_DONE"},
                        },
                    )
                    assert held.status_code == 503, held.text
                if followup == "message-to-busy-child":
                    # Another sender's message already started the child's next turn.
                    await post_child_status({"status": "running"})
                if followup == "message-to-waiting-child":
                    # As restart recovery leaves a child whose turn was still running.
                    subagent_work.register_subagent_work(
                        parent_session_id=parent_id,
                        child_session_id=first_child_id,
                        agent="codex",
                        title="initial",
                    ).status = "waiting"
                if followup in ("message-beside-refused-message", "send-beside-refused-message"):
                    held_send = await hold_next_message(refuse=True)
                if followup == "send-beside-refused-message":
                    # An accepted sys_session_send continues the child as on any path.
                    server_client.sessions[first_child_id] = {
                        "parent_session_id": parent_id,
                        "title": "codex:initial",
                    }
                    continued = await tool_dispatch.execute_tool(
                        tool_name="sys_session_send",
                        arguments=json.dumps({"session_id": first_child_id, "args": "Also."}),
                        server_client=server_client,  # type: ignore[arg-type]
                        conversation_id=parent_id,
                    )
                    assert "error" not in json.loads(continued), continued
                    targets.remove(first_child_id)
                if followup == "refused-message":
                    # Another sender's turn ends while the message is in flight, which is
                    # then refused: that report stays dropped and nothing is written.
                    held_send = await hold_next_message(refuse=True)
                    other = {"response_id": "codex_turn_other"}
                    await post_child_status({"status": "running", **other})
                    await post_child_status({"status": "idle", "output": "OTHER_DONE", **other})
                    held_release.set()
                    assert (await held_send)["delivery"] == "refused"
                    assert server_client.patched == []
                if followup in ("unconfirmed-message", "rejected-message"):
                    # A message whose delivery is unconfirmed may start no turn, and a rejected
                    # one went to a launch that failed, its failure report lost: neither is
                    # tracked.
                    rejected = {"queued": True, "item_id": "item_1", "rejected": True}
                    first = subagent_work.get_subagent_work(first_child_id)
                    server_client.next_answer = rejected if followup == "rejected-message" else {}
                    answer = await send_message(first_child_id, "Maybe.")
                    assert answer.get("delivery", answer.get("rejected")) in ("unconfirmed", True)
                    assert subagent_work.get_subagent_work(first_child_id) is first
                    assert server_client.patched == []
                    assert subagent_work.subagent_wakes_fenced(parent_id) is after_interrupt
                twice = ("repeated-report-two-messages", "repeated-report-live-dispatch")
                repeats = (
                    "repeat-report-during-message",
                    "running-before-repeat-report",
                    *twice,
                    *failed_first,
                    "failure-after-delivered-completion",
                    "failure-after-replayed-reply",
                )
                unnamed = "message-turn-ends-unidentified"
                if followup in ("message-turn-ends-before-registering", unnamed, *repeats):
                    if followup == "repeated-report-live-dispatch":
                        # As a sys_session_send leaves a dispatch, which the message joins.
                        subagent_work.register_subagent_work(
                            parent_session_id=parent_id,
                            child_session_id=first_child_id,
                            agent="codex",
                            title="initial",
                        ).status = "running"
                    # The message's turn runs and ends before the message is accepted.
                    held_send = await hold_next_message(refuse=False)
                    if followup == "repeated-report-two-messages":
                        # A second message to the child waits beside the first.
                        server_client.message_held.clear()
                        beside_send = await hold_next_message(refuse=False)
                    if followup in repeats:
                        # The delivered turn's report is repeated, as a retry would, before
                        # or after the message's native turn starts.
                        turn = {"response_id": "codex_turn_2"}
                        previous = {"status": "idle", "output": "FIRST_DONE"}
                        if followup == "repeat-report-during-message":
                            await post_child_status(previous)
                        if followup == "stale-turn-replayed-during-message":
                            # The ended first turn's edges are replayed, start included.
                            await post_child_status({**stale, "status": "running"})
                            await post_child_status(stale)
                        await post_child_status({"status": "running", **turn})
                        if followup == "running-before-repeat-report":
                            await post_child_status({**previous, "response_id": "codex_turn_1"})
                        done = {"status": "idle", "output": "SECOND_DONE", **turn}
                        await post_child_status(done)
                        if followup in twice:
                            # The new turn's own report is repeated, as a retry would.
                            await post_child_status(done)
                        if followup in late_failure:
                            # The turn's real failure follows its held completion. After a
                            # delivered completion it re-delivers that entry, as on main.
                            await post_child_status({**done, "status": "failed"})
                    elif followup == unnamed:
                        # The message's native turn names no response id, so its dropped
                        # report can't be told from a repeat: the message tracks nothing.
                        await post_child_status({"status": "running"})
                        await post_child_status({"status": "idle", "output": "SECOND_DONE"})
                    else:
                        # The message starts an SDK turn in the child.
                        sdk_resp = await client.post(
                            f"/v1/sessions/{first_child_id}/events",
                            json={
                                "type": "message",
                                "role": "user",
                                "agent_id": "3006a2a399391aa72a65a507ff92dae3",
                                "model": "test-agent",
                                "harness": "openai-agents",
                                "content": [{"type": "input_text", "text": "Wait."}],
                            },
                        )
                        assert sdk_resp.status_code == 202, sdk_resp.text
                        child_gate.set()
                        child_events: list[dict[str, Any]] = []

                        def child_turn_ended() -> bool:
                            queue = runner_app._session_event_queues_ref.get(first_child_id)
                            child_events.extend(_drain_session_event_queue(queue))
                            return {"type": "session.status", "status": "idle"} in child_events

                        await poll_until_async(child_turn_ended, timeout_s=5.0)
                    if followup != "repeated-report-live-dispatch":
                        assert not server_client.wake_seen.is_set()
                    held_release.set()
                    assert await held_send == {"queued": True}
                    if followup == "failure-after-replayed-reply":
                        # The turn's real failure follows its replayed completion.
                        await post_child_status({**done, "status": "failed"})
                    if followup == "repeated-report-two-messages":
                        assert await beside_send == {"queued": True}
                    targets.remove(first_child_id)
                for target in targets:
                    assert await send_message(target, "Continue.") == {"queued": True}
                if followup in ("message-beside-refused-message", "send-beside-refused-message"):
                    held_release.set()
                    assert (await held_send)["delivery"] == "refused"
                assert subagent_work.get_subagent_work(other_id) is None
                if followup == "message-to-busy-child":
                    reaped = subagent_work.reap_stalled_subagent_launches(
                        now=time.time() + 181.0,
                        timeout_s=180.0,
                        mark_terminal=app.state.mark_subagent_terminal_and_wake,
                    )
                    assert reaped == []
            if followup == "message-to-undelivered-child":
                # The parent's inbox returns, and the result kept for it is handed over.
                subagent_work._session_inboxes_ref[parent_id] = session_inbox
                await app.state.recover_undrained_subagent_results(parent_id)
            elif followup == retried:
                # The first turn's report is retried, its acknowledgement lost, after the
                # message's dispatch registered; then the message's own turn runs.
                await post_child_status(first_report)
                turn = {"response_id": "codex_turn_2"}
                await post_child_status({"status": "running", **turn})
                await post_child_status({"status": "idle", "output": "SECOND_DONE", **turn})
            elif followup not in (
                "running-turn-ends-during-message",
                "message-turn-ends-before-registering",
                "repeat-report-during-message",
                "running-before-repeat-report",
                "repeated-report-two-messages",
                "repeated-report-live-dispatch",
                *failed_first,
                "failure-after-delivered-completion",
                "failure-after-replayed-reply",
                "message-turn-ends-unidentified",
            ):
                second_resp = await client.post(
                    f"/v1/sessions/{finished_child_id}/events",
                    json={
                        "type": "external_session_status",
                        "data": {"status": "idle", "output": "SECOND_DONE"},
                    },
                )
                assert second_resp.status_code == 204, second_resp.text
            untracked = followup in (
                "running-turn-ends-during-message",
                "message-turn-ends-unidentified",
            )
            expected = ["FIRST_DONE"] if untracked else ["FIRST_DONE", "SECOND_DONE"]
            if followup == "failure-after-replayed-reply":
                # The turn's failure re-delivers its replayed completion, as on any dispatch.
                expected.append("SECOND_DONE")
            if not untracked:
                await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            # No running dispatch stays open for a turn that already reported.
            failed_last = (*late_failure, "failure-after-replayed-reply")
            outcome = "failed" if followup in failed_last else "completed"
            entry = subagent_work.get_subagent_work(finished_child_id)
            assert entry is not None and (entry.status, entry.delivered) == (outcome, True)
            gate.set()
    finally:
        gate.set()
        child_gate.set()
        held_release.set()
        subagent_work.unregister_subagent_work(first_child_id)
        subagent_work.unregister_subagent_work(second_child_id)
        subagent_work.unregister_child_session(first_child_id)
        subagent_work.note_subagent_child_turn_settled(first_child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
        subagent_work._subagent_recovery_done.discard(parent_id)
        subagent_work._subagent_wake_fences.pop(parent_id, None)
        subagent_work._fenced_subagent_wakes.pop(parent_id, None)

    assert session_inbox.qsize() == len(expected), (
        f"Expected {expected} in the parent inbox, got {session_inbox.qsize()} items."
    )
    items = [session_inbox.get_nowait() for _ in expected]
    assert [item["output"] for item in items] == expected
    assert items[-1]["status"] == outcome
    # A re-delivery while its wake is pending joins that wake.
    assert len(server_client.wake_posts) == min(len(expected), 2), (
        f"Expected one wake per completion, got {len(server_client.wake_posts)} wake posts."
    )
    if not untracked:
        followup_text = server_client.wake_posts[1]["data"]["content"][0]["text"]
        title = "followup" if followup == "second-child" else "initial"
        # The failure joins the wake its replayed completion posted.
        woke = "completed" if followup == "failure-after-replayed-reply" else outcome
        assert f"sub-agent codex/{title} finished ({woke})" in followup_text
        assert "sys_read_inbox" in followup_text
    # The only label writes are dispatch stamps. A message's skips the spawn-tree usage
    # read; a sys_session_send's is main's request.
    unstamped = (
        "second-child",
        "message-to-undelivered-child",
        "message-to-waiting-child",
        "running-turn-ends-during-message",
        "repeated-report-live-dispatch",
        "failure-after-delivered-completion",
        "message-turn-ends-unidentified",
    )
    params = None if followup == "send-beside-refused-message" else {"include_usage": "false"}
    stamps = 0 if followup in unstamped else 1
    assert server_client.patched == [(f"/v1/sessions/{first_child_id}", params)] * stamps


class _PolicyAllowingWakeRecordingServerClient(_WakeRecordingServerClient):
    """Allows the ``PHASE_TOOL_CALL`` check a background task makes before it runs."""

    async def post(self, url: str, **kwargs: Any) -> Any:
        """Allow policy evaluations, else record wakes like the base.

        :param url: Request URL, e.g. ``"/v1/sessions/<id>/policies/evaluate"``.
        :param kwargs: Request kwargs.
        :returns: An allow verdict for policy evaluations, else the base response.
        """
        if url.endswith("/policies/evaluate"):
            return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})
        return await super().post(url, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finishes", "drained_mid_turn", "subagent_finishes", "wakes"),
    [
        pytest.param("after_turn", False, None, True, id="finishes-after-turn-end"),
        pytest.param("mid_turn", False, None, True, id="finishes-mid-turn-undrained"),
        pytest.param("mid_turn", True, None, False, id="finishes-mid-turn-drained"),
        pytest.param("mid_turn", False, "before", True, id="newer-than-subagent-result"),
        pytest.param("mid_turn", False, "after", True, id="older-than-subagent-result"),
    ],
)
async def test_background_task_result_wakes_session_whose_turn_ended(
    monkeypatch: pytest.MonkeyPatch,
    finishes: str,
    drained_mid_turn: bool,
    subagent_finishes: str | None,
    wakes: bool,
) -> None:
    """
    A finished ``sys_call_async`` task wakes its session once no turn can collect it.

    A native harness dispatches ``sys_call_async`` through ``/mcp/execute`` and
    its turn usually ends before the task finishes. The result lands in the
    session inbox, and the runner must post a wake notice to the session's own
    ``/events`` so it takes a turn and calls ``sys_read_inbox``. A result that
    lands mid-turn defers that decision to turn end: the turn may drain it
    itself, in which case a wake would only start an extra turn, even when a
    later cancelled task left its own result unread and a child is still
    running. When a sub-agent result is also waiting, the turn-end notice names
    the newer one.
    """
    session_id = "b7e0c4a1d2f34e5a9c8b7a6f5e4d3c2b"
    child_id = "5d4c3b2a1f0e4d9c8b7a6f5e4d3c2b1a"
    agent_id = "0c1d2e3f4a5b4c6d8e9f0a1b2c3d4e5f"
    spec = AgentSpec(spec_version=1, name="background-agent", async_enabled=True)
    server_client = _PolicyAllowingWakeRecordingServerClient(session_id)
    gate = asyncio.Event()
    harness_client = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_dispatch"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_dispatch"}}),
        ],
        gate,
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
        server_client=server_client,  # type: ignore[arg-type]
    )
    release = asyncio.Event()

    async def _slow_session_list(*_args: Any, **_kwargs: Any) -> str:
        await release.wait()
        return "BACKGROUND_DONE"

    monkeypatch.setattr(tool_dispatch, "_execute_session_query_tool", _slow_session_list)

    async def _call(client: Any, name: str, arguments: dict[str, Any]) -> str:
        resp = await client.post(
            f"/v1/sessions/{session_id}/mcp/execute",
            json={"method": "tools/call", "params": {"name": name, "arguments": arguments}},
        )
        assert resp.status_code == 200, resp.text
        return str(resp.json()["result"]["output"])

    async def _finish_subagent(client: Any) -> None:
        subagent_work.register_subagent_work(
            parent_session_id=session_id,
            child_session_id=child_id,
            agent="researcher",
            title="check",
        )
        resp = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "output": "SUBAGENT_DONE"},
            },
        )
        assert resp.status_code == 204, resp.text
        await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
        server_client.wake_seen.clear()

    try:
        async with _runner_client(app) as client:
            init = await client.post(
                "/v1/sessions",
                json={"session_id": session_id, "agent_id": agent_id, "sub_agent_name": None},
            )
            assert init.status_code == 201, init.text
            turn = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": agent_id,
                    "model": "background-agent",
                    "harness": "openai-agents",
                    "content": [{"type": "input_text", "text": "start the background task"}],
                },
            )
            assert turn.status_code == 202, turn.text
            await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5.0)
            handle = json.loads(
                await _call(client, "sys_call_async", {"tool": "sys_session_list", "args": "{}"})
            )
            inbox = subagent_work._session_inboxes_ref[session_id]
            pending = 1 if subagent_finishes is None else 2

            if finishes == "after_turn":
                gate.set()
                await poll_until_async(
                    lambda: session_id not in app.state.active_turns, timeout_s=5.0
                )
                release.set()
            else:
                if subagent_finishes == "before":
                    await _finish_subagent(client)
                release.set()
                await poll_until_async(
                    lambda: inbox.qsize() == (2 if subagent_finishes == "before" else 1),
                    timeout_s=5.0,
                )
                if subagent_finishes == "after":
                    await _finish_subagent(client)
                if drained_mid_turn:
                    assert "BACKGROUND_DONE" in await _call(client, "sys_read_inbox", {})
                    # A later cancelled task leaves an unread item that owes no wake.
                    release.clear()
                    cancelled = json.loads(
                        await _call(
                            client, "sys_call_async", {"tool": "sys_session_list", "args": "{}"}
                        )
                    )
                    await _call(client, "sys_cancel_async", {"handle_id": cancelled["handle_id"]})
                    await poll_until_async(lambda: inbox.qsize() == 1, timeout_s=5.0)
                    # A child that is still running has nothing to announce either.
                    subagent_work.register_subagent_work(
                        parent_session_id=session_id,
                        child_session_id=child_id,
                        agent="researcher",
                        title="check",
                    )
                # The turn is still active, so it could collect the result itself.
                assert len(server_client.wake_posts) == (0 if subagent_finishes is None else 1)
                gate.set()
                await poll_until_async(
                    lambda: session_id not in app.state.active_turns, timeout_s=5.0
                )

            if wakes:
                await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(server_client.wake_seen.wait(), timeout=0.5)
    finally:
        gate.set()
        release.set()
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(session_id, None)

    if not wakes:
        assert server_client.wake_posts == []
        return
    assert len(server_client.wake_posts) == pending
    wake_text = server_client.wake_posts[-1]["data"]["content"][0]["text"]
    if subagent_finishes == "after":
        assert "sub-agent researcher/check finished" in wake_text
    else:
        assert (
            f"background task {handle['handle_id']} (sys_session_list) finished (completed)"
            in wake_text
        )
    assert "results waiting in inbox" in wake_text
    assert "sys_read_inbox" in wake_text


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed_ack", [False, True], ids=["immediate", "delayed-ack"])
async def test_parent_idle_with_stuck_wake_flag_posts_recovery_wake(
    delayed_ack: bool, tmp_path: Path
) -> None:
    """
    Unread results keep a parent busy through its recovery wake.

    Child A wakes the parent; B finishes during that turn and re-arms the
    wake flag. When the parent ends its turn without reading the inbox, a
    third wake must be scheduled without publishing idle. A later child C
    coalesces against that wake. Headless clients can then await synthesis.
    """

    parent_id = "22b91e208e5501fb8d2b502837391f04"
    child_a = "27cb54833afaf691aacb1bb7ec7ce66b"
    child_b = "06bc724cd3a9b5ee75c95a057a561cfb"
    child_c = "8cc1d911d72dee40ec6956d369f0b55a"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    # Real intake distinguishes a needed recovery episode from a transport replay.
    receiver = create_runner_app(
        process_manager=HarnessProcessManager(tmp_parent=tmp_path / "wake-receiver"),
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    receiver_id = "wake-delivery-receiver"
    receiver.state.begin_turn_slot(receiver_id)
    receiver_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=receiver), base_url="http://receiver"
    )
    release_ack, ack_returned = asyncio.Event(), asyncio.Event()
    accepted: list[str] = []

    class DelayedAcknowledgement(_WakeRecordingServerClient):
        async def post(self, url: str, **kwargs: Any) -> Any:
            if url == self._parent_events_path:
                data = kwargs["json"]["data"]
                response = await receiver_client.post(
                    f"/v1/sessions/{receiver_id}/events",
                    json={"type": "message", **data, "persisted_item_id": data["stable_id"]},
                )
                assert response.status_code == 202, response.text
                accepted.append(response.json()["status"])
                result = await super().post(url, **kwargs)
                if len(self.wake_posts) == 2 and delayed_ack:
                    await release_ack.wait()
                    ack_returned.set()
                return result
            return await super().post(url, **kwargs)

    server_client = DelayedAcknowledgement(parent_id)
    gate = asyncio.Event()
    harness_client = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_rewake"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_rewake"}}),
        ],
        gate,
    )
    pm = _FakeProcessManager(harness_client)  # type: ignore[arg-type]
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_a,
        agent="claude",
        title="debate",
    )

    try:
        async with _runner_client(app) as client:
            # 1. Child A finishes while the parent is idle → first wake.
            resp_a = await client.post(
                f"/v1/sessions/{child_a}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "A_DONE"},
                },
            )
            assert resp_a.status_code == 204, resp_a.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            # Just the idle-parent wake; 0 = never fired, 2 = spurious POST.
            assert len(server_client.wake_posts) == 1, (
                f"Expected the single idle-parent wake, got {len(server_client.wake_posts)}."
            )
            server_client.wake_seen.clear()

            # Start the parent's wake turn (blocking harness holds it active).
            # post_seen resolves only after _run_turn_bg's turn-start clear, so
            # the flag is guaranteed clear for child B below.
            parent_resp = await client.post(
                f"/v1/sessions/{parent_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "7c04e18ef7e3a769f7eecca21b049374",
                    "model": "test-agent",
                    "harness": "openai-agents",
                    "content": [{"type": "input_text", "text": "wake notice"}],
                },
            )
            assert parent_resp.status_code == 202, parent_resp.text
            await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5.0)

            # 2. Child B finishes DURING the active parent turn: not debounced
            # (flag was just cleared), posts its own wake, and re-arms the flag.
            # No new turn starts on this wake, so nothing clears it again.
            subagent_work.register_subagent_work(
                parent_session_id=parent_id,
                child_session_id=child_b,
                agent="gpt",
                title="debate",
            )
            resp_b = await client.post(
                f"/v1/sessions/{child_b}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "B_DONE"},
                },
            )
            assert resp_b.status_code == 204, resp_b.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            # Baseline before the parent idles: A + B, recovery not yet fired.
            # Not 2 → child B posted no distinct wake, so the stuck-flag
            # precondition the fix recovers from is not reproduced.
            wakes_before_idle = len(server_client.wake_posts)
            assert wakes_before_idle == 2, (
                f"Expected 2 wakes (idle-parent A + mid-turn B) before the "
                f"parent goes idle, got {wakes_before_idle}."
            )

            # The receiver consumed both wakes, but the second acknowledgement can lag.
            consumed = receiver.state.session_message_buffers.pop(receiver_id)
            receiver.state.begin_turn_slot(receiver_id, inputs=consumed)
            receiver.state.on_proxy_stream_end(receiver_id)
            receiver.state.begin_turn_slot(receiver_id)

            # End the parent turn with unread results, then await the recovery wake.
            gate.set()
            try:
                await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            except TimeoutError:
                raise AssertionError(
                    "No recovery wake was posted after the parent went idle "
                    "holding a stuck wake flag with a non-empty inbox. The "
                    f"count stayed at {len(server_client.wake_posts)} "
                    "(expected it to grow to 3). This is the multi-round "
                    "fan-out stranding bug: _rewake_parent_if_inbox_stranded "
                    "did not re-arm the wake at turn end."
                ) from None
            # Recovery wake is the 3rd POST. 2 = re-arm never fired (stranding
            # bug); 4 = double-posted.
            assert len(server_client.wake_posts) == 3, (
                f"Expected the recovery wake to bring the count to 3, got "
                f"{len(server_client.wake_posts)}."
            )
            assert accepted == ["buffered", "buffered", "buffered"], accepted
            release_ack.set()
            if delayed_ack:
                await asyncio.wait_for(ack_returned.wait(), timeout=5)

            parent_statuses = [
                event["status"]
                for event in _drain_session_event_queue(
                    runner_app._session_event_queues_ref.get(parent_id)
                )
                if event.get("type") == "session.status"
            ]
            assert parent_statuses[-1] in {"waiting", "running"}
            assert "idle" not in parent_statuses, (
                "Headless clients must not see completion before the inbox recovery turn."
            )
            server_client.wake_seen.clear()

            # Let the turn end so C arrives while the recovery wake is pending.
            _deadline = asyncio.get_running_loop().time() + 5.0
            while app.state.has_active_work():
                if asyncio.get_running_loop().time() > _deadline:
                    raise AssertionError("parent wake turn did not end within 5s")
                await asyncio.sleep(0.01)
            for _ in range(5):
                await asyncio.sleep(0)

            # Child C coalesces against the pending recovery wake.
            subagent_work.register_subagent_work(
                parent_session_id=parent_id,
                child_session_id=child_c,
                agent="claude",
                title="debate",
            )
            resp_c = await client.post(
                f"/v1/sessions/{child_c}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "C_DONE"},
                },
            )
            assert resp_c.status_code == 204, resp_c.text
            for _ in range(10):
                await asyncio.sleep(0)
    finally:
        release_ack.set()
        await receiver_client.aclose()
        gate.set()
        subagent_work.unregister_subagent_work(child_a)
        subagent_work.unregister_subagent_work(child_b)
        subagent_work.unregister_subagent_work(child_c)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # All 3 completions reached the inbox regardless of coalescing; 2 = a
    # completion was lost.
    assert session_inbox.qsize() == 3, (
        f"Expected all 3 completions in the parent inbox, got {session_inbox.qsize()}."
    )
    # Exactly 3 wakes: A + B + recovery, with C coalesced. 4 = fix wrongly woke
    # per-completion; 2 = recovery wake never fired (stranding regression).
    assert len(server_client.wake_posts) == 3, (
        f"Expected exactly 3 wakes (A + B + recovery, with C coalesced), got "
        f"{len(server_client.wake_posts)}."
    )
    # Recovery wake (3rd) names child B — the latest completed at turn end, not
    # C. Its text stays unchanged when the inbox count changes during a retry.
    recovery_text = server_client.wake_posts[2]["data"]["content"][0]["text"]
    assert "sub-agent gpt/debate finished (completed)" in recovery_text, (
        f"Recovery wake should name child B (gpt/debate), the latest "
        f"completed child at turn end; got: {recovery_text!r}"
    )
    assert "results waiting in inbox" in recovery_text, (
        f"Recovery wake should say results are waiting; got: {recovery_text!r}"
    )
    assert "sys_read_inbox" in recovery_text


@pytest.mark.asyncio
async def test_parent_idle_with_stuck_wake_flag_and_drained_inbox_clears_flag() -> None:
    """
    A parent idling with a stuck wake flag but an EMPTY inbox clears the flag.

    Companion to ``test_parent_idle_with_stuck_wake_flag_posts_recovery_wake``,
    which covers the stuck-flag + *non-empty* inbox case (re-arm a recovery
    wake). This guards the sibling variant the reviewer flagged:
    the parent consumes a mid-turn wake as an injection AND drains
    ``sys_read_inbox`` in that *same* live turn, so the turn ends with the
    debounce flag still set (turn start is the only place it clears) but the
    inbox already emptied. The buggy helper returned early on
    ``inbox.empty()`` WITHOUT discarding the flag, so the flag stayed stuck
    forever — and the NEXT child completion was debounced and stranded. The
    fix (``_rewake_parent_if_inbox_stranded``) discards the flag on idle
    *regardless* of inbox state, posting a recovery wake only when results
    remain.

    The closure-local ``_subagent_wake_pending`` set lives inside
    ``create_runner_app`` and has no module-level ref (unlike
    ``_session_inboxes_ref``), so the flag-clear is asserted *behaviorally* —
    which is also the stronger, user-facing claim: a subsequent child
    completion WAKES the parent (fresh POST) instead of being silently
    debounced. A stuck flag would suppress that wake, which is exactly the
    stranding the fix prevents. This is the discriminator: it goes red on the
    buggy ``inbox.empty()``-returns-without-discard ordering and green on the
    fix.

    Sequence (wake counts bracketed): (1) child A completes idle → wake [1],
    parent turn starts (clears flag); (2) child B completes mid-turn → wake
    [2], re-arms flag (A's + B's results now both queued); (3) the test drains
    the inbox to EMPTY in-turn (mirrors the parent draining via
    ``sys_read_inbox`` during its live turn) — flag stays set; (4) the turn
    ends idle → helper discards the stuck flag and, because the inbox is
    empty, posts NO recovery wake (count stays [2]); (5) child C completes
    post-idle → because the flag was cleared, C is NOT debounced and posts a
    fresh wake [3]. Under the bug, step 4 leaves the flag set, so step 5's C
    is debounced (count stays [2]) and C's result strands.
    """

    parent_id = "8f0e87b24df3f773e7f8de693347dad9"
    child_a = "95dae25caa3d012baa1a1309cde1674b"
    child_b = "f92aa6bcffbfc5ed559a93d8c9404572"
    child_c = "41967d48eb327dd8f2f6e4442977c813"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    gate = asyncio.Event()
    harness_client = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_drained"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_drained"}}),
        ],
        gate,
    )
    pm = _FakeProcessManager(harness_client)  # type: ignore[arg-type]
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_a,
        agent="claude",
        title="debate",
    )

    try:
        async with _runner_client(app) as client:
            # 1. Child A finishes while the parent is idle → first wake.
            resp_a = await client.post(
                f"/v1/sessions/{child_a}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "A_DONE"},
                },
            )
            assert resp_a.status_code == 204, resp_a.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            # Just the idle-parent wake; 0 = never fired, 2 = spurious POST.
            assert len(server_client.wake_posts) == 1, (
                f"Expected the single idle-parent wake, got {len(server_client.wake_posts)}."
            )
            server_client.wake_seen.clear()

            # Start the parent's wake turn (blocking harness holds it active).
            # post_seen resolves only after _run_turn_bg's turn-start clear, so
            # the flag is guaranteed clear for child B below.
            parent_resp = await client.post(
                f"/v1/sessions/{parent_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "d99814e82ffc3ad874ca24f44a86ffc7",
                    "model": "test-agent",
                    "harness": "openai-agents",
                    "content": [{"type": "input_text", "text": "wake notice"}],
                },
            )
            assert parent_resp.status_code == 202, parent_resp.text
            await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5.0)

            # 2. Child B finishes DURING the active parent turn: not debounced
            # (flag was just cleared), posts its own wake, and re-arms the flag.
            # No new turn starts on this wake, so nothing clears it again.
            subagent_work.register_subagent_work(
                parent_session_id=parent_id,
                child_session_id=child_b,
                agent="gpt",
                title="debate",
            )
            resp_b = await client.post(
                f"/v1/sessions/{child_b}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "B_DONE"},
                },
            )
            assert resp_b.status_code == 204, resp_b.text
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            # Baseline before the drain: A + B wakes fired, recovery not yet.
            # Not 2 → child B posted no distinct wake, so the stuck-flag
            # precondition the fix recovers from is not reproduced.
            wakes_before_drain = len(server_client.wake_posts)
            assert wakes_before_drain == 2, (
                f"Expected 2 wakes (idle-parent A + mid-turn B) before the "
                f"inbox is drained, got {wakes_before_drain}."
            )

            # 3. Drain the inbox to EMPTY while the turn is still active — the
            # B wake_seen above guarantees both completions are already queued
            # (delivery put_nowait precedes the wake task). This stands in for
            # the parent draining sys_read_inbox during its live turn: the
            # debounce flag is still set (only turn start clears it), but the
            # inbox is now empty. This is the precondition the non-empty-inbox
            # sibling test deliberately never creates.
            drained = 0
            while not session_inbox.empty():
                session_inbox.get_nowait()
                drained += 1
            # A + B were delivered into the inbox before either wake task ran.
            # Not 2 → a completion never reached the inbox (delivery regression),
            # which would invalidate the empty-inbox precondition below.
            assert drained == 2, (
                f"Expected to drain A's + B's queued completions (2), got "
                f"{drained}; the empty-inbox-at-idle precondition is invalid."
            )
            assert session_inbox.empty(), "inbox must be empty before the turn ends"

            # 4. End the parent turn → _check_and_start_next_turn runs the
            # stuck-flag clear. The inbox is empty, so NO recovery wake posts;
            # the only observable here is that the flag was discarded, which
            # step 5 proves. Wait for the turn to fully end (no recovery wake
            # to await on, unlike the non-empty-inbox sibling).
            gate.set()
            _deadline = asyncio.get_running_loop().time() + 5.0
            while app.state.has_active_work():
                if asyncio.get_running_loop().time() > _deadline:
                    raise AssertionError("parent wake turn did not end within 5s")
                await asyncio.sleep(0.01)
            for _ in range(5):
                await asyncio.sleep(0)
            # No recovery wake fired on the empty inbox: still 2. A 3rd here
            # would mean the helper wrongly re-armed a wake with nothing
            # stranded (the non-empty path leaking into the empty case).
            assert len(server_client.wake_posts) == 2, (
                f"Expected no recovery wake on the drained (empty) inbox, "
                f"got {len(server_client.wake_posts)} wakes."
            )

            # 5. Child C finishes post-idle. If step 4 cleared the stuck flag
            # (the fix), C is NOT debounced and posts a FRESH wake. If the flag
            # stayed stuck (the bug: inbox.empty() returned before discard), C
            # is debounced and its result strands with no wake — the exact
            # regression this guards. Await the wake directly: under the bug it
            # never posts and this wait_for times out.
            subagent_work.register_subagent_work(
                parent_session_id=parent_id,
                child_session_id=child_c,
                agent="claude",
                title="debate",
            )
            resp_c = await client.post(
                f"/v1/sessions/{child_c}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "C_DONE"},
                },
            )
            assert resp_c.status_code == 204, resp_c.text
            try:
                await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            except TimeoutError:
                raise AssertionError(
                    "No wake was posted for child C after the parent idled with "
                    "a drained (empty) inbox. The wake count stayed at "
                    f"{len(server_client.wake_posts)} (expected it to grow to "
                    "3). This is the drained-inbox stuck-flag bug: "
                    "_rewake_parent_if_inbox_stranded returned on inbox.empty() "
                    "WITHOUT discarding _subagent_wake_pending, so child C was "
                    "debounced and stranded."
                ) from None
    finally:
        gate.set()
        subagent_work.unregister_subagent_work(child_a)
        subagent_work.unregister_subagent_work(child_b)
        subagent_work.unregister_subagent_work(child_c)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # Child C posted the 3rd wake: the stuck flag was cleared on idle. 2 = flag
    # stayed stuck and C was debounced (the regression); 4 = a spurious extra
    # wake (e.g. an erroneous empty-inbox recovery POST in step 4).
    assert len(server_client.wake_posts) == 3, (
        f"Expected exactly 3 wakes (A + B + C's post-clear wake), got "
        f"{len(server_client.wake_posts)}."
    )
    # The 3rd wake is C's: it names child C and steers the parent to drain.
    # A wrong name would mean a different completion posted this wake.
    c_wake_text = server_client.wake_posts[2]["data"]["content"][0]["text"]
    assert "sub-agent claude/debate finished (completed)" in c_wake_text, (
        f"Third wake should name child C (claude/debate); got: {c_wake_text!r}"
    )
    assert "sys_read_inbox" in c_wake_text
    # C's completion reached the inbox (1 item, queued after the step-3 drain).
    # Under the bug C still delivers, but with no wake the parent never learns
    # to drain it — 0 here would instead mean C's delivery itself regressed.
    assert session_inbox.qsize() == 1, (
        f"Expected child C's completion alone in the drained inbox, got {session_inbox.qsize()}."
    )
    delivered_c = session_inbox.get_nowait()
    assert delivered_c["status"] == "completed"
    assert delivered_c["output"] == "C_DONE"


@pytest.mark.asyncio
async def test_repeat_identical_recovery_wake_is_suppressed() -> None:
    """
    A recovery wake identical to the previous one is skipped, not re-posted.

    The stranded-inbox recovery wake (``_rewake_parent_if_inbox_stranded``)
    re-nudges a parent that idled without draining. In a steady-state
    homogeneous fan-out — many same-named children, the parent draining at
    roughly the completion rate so the inbox count plateaus — the latest
    child's label and the pending count don't change between turn boundaries,
    so the recovery wake would repeat the *same* ``[System: ...]`` line every
    round. That verbatim repeat is pure spam: the parent already holds that
    exact instruction. The fix records the last delivered re-wake per parent
    and skips a follow-up re-wake that matches it.

    The critical companion guarantee — the FIRST recovery wake still fires
    even when it matches an earlier *completion* wake — is pinned by
    ``test_parent_idle_with_stuck_wake_flag_posts_recovery_wake``; only
    repeat *re-wakes* are deduped, never completion notices.

    Sequence (wake counts bracketed): children share the ``gp/fanout`` label so
    the notices can match. (1) child A completes idle → wake [1]; parent turn
    T1 starts (clears flag); (2) child B completes mid-T1 → completion wake [2],
    re-arms flag; (3) T1 ends → recovery wake [3] ``gp/fanout … 2 results``
    (recorded as the last re-wake); (4) parent turn T2 starts (clears flag),
    the test drains one inbox item then child C completes mid-T2, bringing the
    count back to 2 → completion wake [4] (a fresh completion always posts);
    (5) T2 ends → the recovery wake would again be ``gp/fanout … 2 results`` —
    identical to step 3 — so it is SKIPPED (count stays [4]). Without the fix
    step 5 posts a 5th, duplicate wake — the discriminator.
    """

    parent_id = "b3d5c9f1a26e4708b1f0c4d29e7a6f13"
    child_a = "5f2a1c8b90d34e6fa7c1b2d3e4f50617"
    child_b = "6a3b2d9c81e45f70b8d2c3e4f5061728"
    child_c = "7b4c3e0d92f560810c9e4d5a6b172839"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    gate = asyncio.Event()
    harness_client = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_dedupe"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_dedupe"}}),
        ],
        gate,
    )
    pm = _FakeProcessManager(harness_client)  # type: ignore[arg-type]
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    for child in (child_a, child_b, child_c):
        subagent_work.register_subagent_work(
            parent_session_id=parent_id,
            child_session_id=child,
            agent="gp",
            title="fanout",
        )

    async def _start_blocking_parent_turn() -> None:
        """Post a parent message and wait for the (blocking) turn to start.

        ``post_seen`` resolves only after ``_run_turn_bg`` clears the wake
        flag, so callers know the flag is clear before completing a child.
        """
        harness_client.post_seen.clear()
        parent_resp = await client.post(
            f"/v1/sessions/{parent_id}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "c1d2e3f4a5b60718293a4b5c6d7e8f90",
                "model": "test-agent",
                "harness": "openai-agents",
                "content": [{"type": "input_text", "text": "wake notice"}],
            },
        )
        assert parent_resp.status_code == 202, parent_resp.text
        await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5.0)

    async def _complete_child(child_id: str, output: str) -> None:
        resp = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={"type": "external_session_status", "data": {"status": "idle", "output": output}},
        )
        assert resp.status_code == 204, resp.text

    async def _wait_turn_idle() -> None:
        deadline = asyncio.get_running_loop().time() + 5.0
        while app.state.has_active_work():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("parent turn did not end within 5s")
            await asyncio.sleep(0.01)
        for _ in range(5):
            await asyncio.sleep(0)

    try:
        async with _runner_client(app) as client:
            # 1. Child A completes idle → first wake.
            await _complete_child(child_a, "A_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()

            # 2. Start T1, then child B completes mid-turn → completion wake,
            #    re-arms the flag with no later turn to clear it.
            await _start_blocking_parent_turn()
            await _complete_child(child_b, "B_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            assert len(server_client.wake_posts) == 2, (
                f"Expected A + B wakes before T1 ends, got {len(server_client.wake_posts)}."
            )

            # 3. End T1 → recovery wake (the first re-wake). It matches child
            #    B's completion wake verbatim yet must still fire — that
            #    contract is guarded elsewhere; here it seeds the last-re-wake
            #    record used to dedupe step 5.
            gate.set()
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            assert len(server_client.wake_posts) == 3, (
                f"Expected the recovery wake to bring the count to 3, got "
                f"{len(server_client.wake_posts)}."
            )
            recovery_text = server_client.wake_posts[2]["data"]["content"][0]["text"]
            assert "sub-agent gp/fanout finished (completed)" in recovery_text
            assert "results waiting in inbox" in recovery_text
            await _wait_turn_idle()

            # 4. Start T2 (clears the flag). Drain one inbox item, then child C
            #    completes mid-T2 — the count returns to 2, so C's completion
            #    wake is identical text to the step-3 recovery wake. A fresh
            #    completion always posts (never deduped), so this is wake [4].
            gate.clear()
            await _start_blocking_parent_turn()
            assert not session_inbox.empty()
            session_inbox.get_nowait()
            await _complete_child(child_c, "C_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            assert len(server_client.wake_posts) == 4, (
                f"Expected child C's completion wake as the 4th, got "
                f"{len(server_client.wake_posts)}."
            )

            # 5. End T2 → the recovery wake would repeat "gp/fanout … 2 results"
            #    verbatim (identical to step 3), so it must be SUPPRESSED. Give a
            #    wrongly-scheduled 5th wake room to land before asserting.
            gate.set()
            await _wait_turn_idle()
            parent_statuses = [
                event["status"]
                for event in _drain_session_event_queue(
                    runner_app._session_event_queues_ref.get(parent_id)
                )
                if event.get("type") == "session.status"
            ]
            assert parent_statuses[-1] == "idle", "A suppressed duplicate wake must settle."
    finally:
        gate.set()
        for child in (child_a, child_b, child_c):
            subagent_work.unregister_subagent_work(child)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # Exactly 4 wakes: A + B + recovery + C's completion. A 5th would be the
    # duplicate recovery wake this fix suppresses; 3 would mean C's genuine
    # completion notice was wrongly swallowed.
    assert len(server_client.wake_posts) == 4, (
        f"Expected the repeat recovery wake to be suppressed (4 wakes total), "
        f"got {len(server_client.wake_posts)}."
    )


@pytest.mark.asyncio
async def test_recovery_wake_fires_again_for_an_episode_after_a_full_drain() -> None:
    """
    A full inbox drain ends the stranding episode, so dedupe must not carry over.

    ``_last_rewake_notice`` suppresses a recovery wake that repeats the previous
    one verbatim (see
    ``test_repeat_identical_recovery_wake_is_suppressed``). That record describes
    *outstanding* work, so it goes stale the moment the parent drains: a later
    fan-out round that happens to produce the same label and pending count is a
    genuinely new stranding episode and is still owed its nudge. Without
    clearing the record on drain the parent is left holding undelivered results
    with the wake flag cleared — nothing re-arms it once every child has
    finished, which is the exact strand ``_rewake_parent_if_inbox_stranded``
    exists to break.

    Sequence (wake counts bracketed), all children sharing the ``gp/fanout``
    label so the notices can match. Episode 1: (1) child A completes idle →
    wake [1]; (2) parent turn T1 starts, child B completes mid-T1 → wake [2],
    re-arming the flag; (3) T1 ends → recovery wake [3] ``… 2 results``,
    recorded. (4) Turn T2 drains BOTH items and ends with the inbox empty —
    episode over. Episode 2: (5) child C completes → wake [4]; (6) turn T3
    starts, child D completes mid-T3 → wake [5], count back to 2. (7) T3 ends →
    the recovery wake reads ``… 2 results``, matching step 3, but the drain in
    step 4 cleared the record, so it MUST still fire → wake [6]. Carrying the
    record across the drain yields 5 and a parent stranded on 2 results — the
    discriminator.
    """

    parent_id = "a1b2c3d4e5f60718293a4b5c6d7e8f01"
    child_a = "11112c8b90d34e6fa7c1b2d3e4f50617"
    child_b = "22222d9c81e45f70b8d2c3e4f5061728"
    child_c = "33333e0d92f560810c9e4d5a6b172839"
    child_d = "44444f1e03a671920dae5e6b7c28394a"
    children = (child_a, child_b, child_c, child_d)
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    gate = asyncio.Event()
    harness_client = _BlockingHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_drain"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_drain"}}),
        ],
        gate,
    )
    pm = _FakeProcessManager(harness_client)  # type: ignore[arg-type]
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    for child in children:
        subagent_work.register_subagent_work(
            parent_session_id=parent_id,
            child_session_id=child,
            agent="gp",
            title="fanout",
        )

    async def _start_blocking_parent_turn() -> None:
        """Post a parent message and wait for the (blocking) turn to start.

        ``post_seen`` resolves only after ``_run_turn_bg`` clears the wake flag,
        so callers know the flag is clear before completing a child.
        """
        harness_client.post_seen.clear()
        parent_resp = await client.post(
            f"/v1/sessions/{parent_id}/events",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "c1d2e3f4a5b60718293a4b5c6d7e8f90",
                "model": "test-agent",
                "harness": "openai-agents",
                "content": [{"type": "input_text", "text": "wake notice"}],
            },
        )
        assert parent_resp.status_code == 202, parent_resp.text
        await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5.0)

    async def _complete_child(child_id: str, output: str) -> None:
        resp = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={"type": "external_session_status", "data": {"status": "idle", "output": output}},
        )
        assert resp.status_code == 204, resp.text

    async def _wait_turn_idle() -> None:
        deadline = asyncio.get_running_loop().time() + 5.0
        while app.state.has_active_work():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("parent turn did not end within 5s")
            await asyncio.sleep(0.01)
        for _ in range(5):
            await asyncio.sleep(0)

    try:
        async with _runner_client(app) as client:
            # Episode 1, steps 1-3: strand the inbox at 2 and take the recovery
            # wake, which records "… 2 results" as the last re-wake.
            await _complete_child(child_a, "A_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            await _start_blocking_parent_turn()
            await _complete_child(child_b, "B_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            gate.set()
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            await _wait_turn_idle()
            assert len(server_client.wake_posts) == 3, (
                f"Expected A + B + recovery wakes to end episode 1, got "
                f"{len(server_client.wake_posts)}."
            )
            assert (
                "results waiting in inbox"
                in (server_client.wake_posts[2]["data"]["content"][0]["text"])
            )

            # Step 4: the parent fully drains during T2, ending the episode.
            gate.clear()
            await _start_blocking_parent_turn()
            while not session_inbox.empty():
                session_inbox.get_nowait()
            gate.set()
            await _wait_turn_idle()
            assert len(server_client.wake_posts) == 3, (
                f"A drained inbox owes no wake, got {len(server_client.wake_posts)}."
            )

            # Episode 2, steps 5-6: two new children bring the count back to 2,
            # so the pending recovery notice matches episode 1's verbatim.
            gate.clear()
            await _complete_child(child_c, "C_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            await _start_blocking_parent_turn()
            await _complete_child(child_d, "D_DONE")
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            server_client.wake_seen.clear()
            assert len(server_client.wake_posts) == 5, (
                f"Expected C + D completion wakes in episode 2, got "
                f"{len(server_client.wake_posts)}."
            )

            # Step 7: T3 ends → the new episode's recovery wake must fire even
            # though its text matches episode 1's. Swallow the wait timeout so a
            # missing wake surfaces as the count assertion below, not a
            # TimeoutError.
            gate.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            await _wait_turn_idle()
    finally:
        gate.set()
        for child in children:
            subagent_work.unregister_subagent_work(child)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert len(server_client.wake_posts) == 6, (
        f"Expected episode 2's recovery wake to fire after the drain (6 wakes "
        f"total), got {len(server_client.wake_posts)}."
    )
    assert not session_inbox.empty(), "The stranded results should still be waiting."


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_id", [None, "codex_turn_1"])
async def test_replayed_idle_status_after_inbox_drain_is_acknowledged(turn_id: str | None) -> None:
    """
    Replayed terminal status after parent drain is a benign duplicate.

    ``sys_read_inbox`` removes delivered work after the parent collects it.
    The runner keeps a delivered tombstone so a later native forwarder replay
    sees an already-delivered ack instead of a false ``missing_work_entry``
    503 for a still-known child session. Once a message to the child registers
    a dispatch, a further replay naming its turn still doesn't settle it: the
    message's own turn does.
    """
    from omnigent.runner.tool_dispatch import execute_tool

    parent_id = "fde99284fcd969bcadb10a80290e6dc5"
    child_id = "6ce8004b6fc222e4a2794d177dc55042"
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _MessageAckingWakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="drained",
    )
    subagent_work.register_child_session(
        child_id, parent_session_id=parent_id, title="worker", tool="worker", session_name="w"
    )

    idle_event = {
        "type": "external_session_status",
        "data": {"status": "idle", "output": "DONE_AND_DRAINED", "response_id": turn_id},
    }

    async def _policy_handler(request: httpx.Request) -> httpx.Response:
        """
        Allow the parent TOOL_RESULT policy check during inbox drain.

        :param request: Policy-evaluation request from ``sys_read_inbox``.
        :returns: Allow verdict for the delayed sub-agent output.
        """
        if (
            request.method == "POST"
            and request.url.path == f"/v1/sessions/{parent_id}/policies/evaluate"
        ):
            return httpx.Response(200, json={"result": "POLICY_ACTION_UNSPECIFIED"})
        return httpx.Response(404, json={"error": str(request.url)})

    try:
        async with _runner_client(app) as client:
            create_resp = await client.post(
                "/v1/sessions",
                json={
                    "session_id": child_id,
                    "agent_id": "c14cab5182af3847da17636fdc7644e0",
                    "sub_agent_name": "worker",
                },
            )
            assert create_resp.status_code == 201, create_resp.text
            first_resp = await client.post(f"/v1/sessions/{child_id}/events", json=idle_event)
            assert first_resp.status_code == 204, first_resp.text
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_policy_handler),
                base_url="http://server",
            ) as policy_client:
                drain_output = await execute_tool(
                    tool_name="sys_read_inbox",
                    arguments="{}",
                    server_client=policy_client,
                    conversation_id=parent_id,
                    session_inbox=session_inbox,
                )
            assert subagent_work.get_subagent_work(child_id) is None
            replay_resp = await client.post(f"/v1/sessions/{child_id}/events", json=idle_event)
            if turn_id is not None:
                # A message's dispatch is left to its own turn.
                sent = await execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": child_id, "message": "Next."}),
                    server_client=server_client,  # type: ignore[arg-type]
                    conversation_id=parent_id,
                )
                assert json.loads(sent) == {"queued": True}
                replayed_again = await client.post(
                    f"/v1/sessions/{child_id}/events", json=idle_event
                )
                assert replayed_again.status_code == 204, replayed_again.text
                data = {"status": "idle", "output": "NEXT_DONE", "response_id": "codex_turn_2"}
                next_resp = await client.post(
                    f"/v1/sessions/{child_id}/events", json={**idle_event, "data": data}
                )
                assert next_resp.status_code == 204, next_resp.text
    finally:
        subagent_work.unregister_child_session(child_id)
        subagent_work.unregister_subagent_work(child_id)
        subagent_work.unregister_subagent_work_for_session(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    assert "DONE_AND_DRAINED" in drain_output
    assert replay_resp.status_code == 204, replay_resp.text
    delivered = [session_inbox.get_nowait()["output"] for _ in range(session_inbox.qsize())]
    assert delivered == (["NEXT_DONE"] if turn_id else [])
    assert len(server_client.patched) == (1 if turn_id else 0)


@pytest.mark.asyncio
async def test_concurrent_subagent_completions_coalesce_into_one_wake() -> None:
    """
    A fan-out's completions debounce to a single wake POST.

    When a parent dispatches several workers and they finish close together,
    each completion is delivered to the parent inbox, but only the FIRST posts
    a wake notice — the rest are suppressed while that wake is outstanding.
    The one wake turn drains the whole inbox via sys_read_inbox. Without the
    debounce, N completions POST N synthetic /events messages, churning turns
    and tripping the executor's per-turn tool-context guard ("no active turn
    context") — the regression this guards against.
    """

    parent_id = "0c51258a4c62e5c390402b8473ae8271"
    child_ids = [
        "cef7ed6e3019655ad11ad769184a43a7",
        "62e17066cdf6a5a732c054faefb7ef39",
        "a0c5b28f0854df92006a4ff0c857ac3a",
    ]
    session_inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    server_client = _WakeRecordingServerClient(parent_id)
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        server_client=server_client,  # type: ignore[arg-type]
    )

    subagent_work._session_inboxes_ref[parent_id] = session_inbox
    for idx, child_id in enumerate(child_ids):
        subagent_work.register_subagent_work(
            parent_session_id=parent_id,
            child_session_id=child_id,
            agent="claude_code",
            title=f"worker-{idx}",
        )

    try:
        async with _runner_client(app) as client:
            for child_id in child_ids:
                resp = await client.post(
                    f"/v1/sessions/{child_id}/events",
                    json={
                        "type": "external_session_status",
                        "data": {"status": "idle", "output": f"DONE_{child_id}"},
                    },
                )
                assert resp.status_code == 204, resp.text
            # Let the (single, debounced) wake task and any suppressed ones run.
            await asyncio.wait_for(server_client.wake_seen.wait(), timeout=5.0)
            for _ in range(5):
                await asyncio.sleep(0)
    finally:
        for child_id in child_ids:
            subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)

    # All three completions were delivered to the parent inbox...
    assert session_inbox.qsize() == 3, (
        f"Expected all 3 completions in the parent inbox, got {session_inbox.qsize()}."
    )
    # ...but only ONE wake notice was posted (the other two were debounced).
    # A count of 3 means the debounce regressed and the wake storm is back.
    assert len(server_client.wake_posts) == 1, (
        f"Expected exactly one (debounced) wake POST for the fan-out, got "
        f"{len(server_client.wake_posts)}."
    )


@pytest.mark.asyncio
async def test_events_interrupt_on_native_session_injects_escape_without_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` with ``{"type": "interrupt"}`` on a claude-native
    session sends Escape to the pane — and nothing else to the transcript.

    The interrupt handler's whole job is the Escape keystroke. This test
    pins the three properties of that handler:

    1. ``inject_interrupt`` is called with the bridge dir derived from
       the conversation id (the Escape keystroke that actually stops
       Claude).
    2. NO ``[System: interrupted]`` marker is appended to the runner's
       in-memory ``_session_histories``. That synthetic marker is for
       in-process LLM harnesses, where the runner's history is the
       model's next-turn context; Claude-native owns its own session and
       records the interrupt in its own (forwarder-mirrored) transcript,
       so persisting a forged ``role:"user"`` marker only diverged the
       AP-side mirror from Claude's real transcript.
    3. NO ``session.status: idle`` is enqueued: idle on interrupt now
       comes solely from the terminal's PTY-activity watcher (it sees
       the pane quiesce after the Escape), which also keeps the session
       ``running`` if the interrupt didn't take. Synthesizing idle here
       would bypass the watcher's running/idle dedupe and could strand
       the UI on idle.

    If side effect 1 is missing, the Escape never lands and Claude keeps
    generating; if a marker reappears in 2, the holdover that forged the
    user bubble is back; if a synthesized idle reappears in 3, the
    watcher desync bug is back.
    """
    from omnigent.runner.app import _session_event_queues_ref, _session_histories_ref
    from omnigent.spec.types import ExecutorSpec

    captured_inject: list[Any] = []

    def _fake_inject(bridge_dir: Any, *, timeout_s: float) -> None:
        """Record the call and return without touching tmux."""
        captured_inject.append((bridge_dir, timeout_s))

    monkeypatch.setattr(claude_native_bridge, "inject_interrupt", _fake_inject)

    # Native spec: executor.type="omnigent" + config.harness="claude-native"
    # is the canonical shape the runner reads at session start to
    # populate _session_spec_cache; _session_harness_name reads it
    # back at interrupt time to pick the right dispatch branch.
    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        # POST /v1/sessions seeds _session_spec_cache so the
        # interrupt dispatch can detect "claude-native".
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "664449321754215750a1d43e89fca21e",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        # POST /events with type=interrupt. By the time this returns,
        # ``_handle_claude_native_interrupt`` has fully run — the sync
        # history mutation (``_append_cancellation_items``) and the
        # sub-agent wake finished before the response. So we can read
        # both ``_session_histories`` and ``_session_event_queues`` from
        # the test without any subscribe / sleep dance.
        int_resp = await client.post(
            "/v1/sessions/664449321754215750a1d43e89fca21e/events",
            json={"type": "interrupt"},
        )

        # Snapshot history + drain queue BEFORE deleting the session.
        # DELETE clears ``_session_histories`` and pops the queue from
        # ``_session_event_queues``, so reading after delete would
        # always see empty.
        captured_history = list(_session_histories_ref.get("664449321754215750a1d43e89fca21e", []))
        queue = _session_event_queues_ref.get("664449321754215750a1d43e89fca21e")
        assert queue is not None, (
            "Session creation should have initialized the event queue "
            "for ``664449321754215750a1d43e89fca21e``; ``_session_event_queues_ref`` is "
            "missing the entry, so we couldn't drain it to verify the "
            "interrupt handler did not enqueue a synthesized idle."
        )
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    # 1) tmux Escape was sent via inject_interrupt.
    # 0 = the dispatch fell through to the generic forward-to-harness
    # path (which 404s for native — silent regression).
    assert int_resp.status_code == 204, (
        f"Native interrupt must return 204 from /events; "
        f"got {int_resp.status_code}: {int_resp.text}"
    )
    assert len(captured_inject) == 1, (
        f"Expected one inject_interrupt call, got {len(captured_inject)}. "
        f"If 0, the dispatch in /events did not route to the native "
        f"handler — possibly _session_harness_name returned the wrong "
        f"canonical name."
    )
    bridge_dir, timeout_s = captured_inject[0]
    assert bridge_dir == bridge_dir_for_conversation_id("664449321754215750a1d43e89fca21e")
    # 1.0s short timeout: UI stop must feel snappy. If this becomes
    # the helper's 30s default, the user's click would hang on any
    # missing tmux.json.
    assert timeout_s == 1.0

    # 2) NO cancellation marker is appended to the runner's in-memory
    # history. The native interrupt must not forge a [System: interrupted]
    # user message into the AP-side mirror — Claude records the interrupt
    # in its own transcript. If a marker reappears, _append_cancellation_items
    # was wired back into the native handler.
    markers = [
        h
        for h in captured_history
        if h.get("type") == "message"
        and h.get("role") == "user"
        and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
    ]
    assert markers == [], (
        f"Expected no [System: interrupted] marker in history, got "
        f"{len(markers)}. If 1, _append_cancellation_items was re-invoked "
        f"by the native interrupt handler — the holdover that forged a "
        f"user bubble into the mirror is back. History: {captured_history!r}"
    )

    # 3) The interrupt handler must NOT synthesize session.status: idle.
    # Idle on interrupt now comes from the terminal's PTY activity watcher
    # (it sees the pane quiesce after the Escape) — the single source of
    # truth, which also keeps the session ``running`` if the interrupt
    # didn't take. Synthesizing idle here would bypass the watcher's
    # running/idle dedupe and could strand the UI on idle. This guards
    # against re-adding the pre-PTY synthesized idle.
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert status_idle == [], (
        f"The native interrupt handler must not enqueue session.status: idle "
        f"(the PTY watcher emits it on quiesce); got {status_idle!r} on the "
        f"queue: {queued_events!r}."
    )


@pytest.mark.parametrize(
    ("harness", "expected_statuses"),
    [
        # claude-native's working status is owned by the PTY-activity
        # watcher, so the runner injection task must not publish its
        # own running/idle edges.
        ("claude-native", []),
        # codex-native may use the runner's running edge so the thread
        # shows work as soon as Omnigent accepts the turn, but must not use the
        # runner's idle edge because the injection task completes before
        # the user-visible Codex turn.
        ("codex-native", ["running"]),
        # antigravity-native's reader owns idle for a turn it saw start, and the
        # executor ends a turn only once agy has. A turn the reader never saw, as
        # here with no reader, gets the runner's idle so it does not stay running.
        ("antigravity-native", ["running", "idle"]),
        # Non-terminal harnesses have no external lifecycle observer; the
        # runner turn remains their source of truth.
        ("openai-agents", ["running", "idle"]),
    ],
)
@pytest.mark.asyncio
async def test_message_turn_lifecycle_status_suppressed_for_terminal_backed_harnesses(
    harness: str,
    expected_statuses: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Runner lifecycle status is edge-specific for terminal-backed harnesses.

    First-principles invariant: the thread's "Working…" indicator should
    represent the user-visible model turn. For claude-native, the runner
    turn is only a pane-injection task, so its ``running`` and ``idle`` edges
    are both suppressed. For codex-native, the runner's ``running`` edge is a
    useful immediate signal that Omnigent accepted the turn, but its ``idle`` edge
    is invalid because the injection task finishes before Codex is done.

    Drives the real ``POST /events`` message path and waits for the
    background injection turn to finish, so both the synchronous ``running``
    edge and the invalid injection-task ``idle`` edge are observable if they
    regress.

    :param harness: Harness configured for the session, e.g.
        ``"codex-native"``.
    :param expected_statuses: Runner-published lifecycle statuses expected
        on the session stream, e.g. ``["running", "idle"]``.
    :returns: None.
    """
    from omnigent.runner.app import _session_event_queues_ref

    isolate_provider_resolution(monkeypatch, tmp_path / "config")
    session_id = uuid.uuid4().hex
    spec = AgentSpec(
        spec_version=1,
        name="t",
        # executor.type="omnigent" + config.harness=<harness> is the
        # canonical shape the runner reads at session start to populate
        # _session_spec_cache; _session_harness_name reads it back to
        # decide whether a PTY watcher owns this session's status.
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}),
    )
    browser_labels: list[object] = []
    relay_labels = {"omnigent.test/source": "first-turn-fallback"}
    if harness == "antigravity-native":
        from omnigent.harnesses.antigravity_native import bridge as agy_bridge
        from omnigent.tools import browser_agent_tools

        async def labels(**_kwargs: Any) -> dict[str, str]:
            return relay_labels

        async def skip_auto_create(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("exercise the first-turn relay fallback")

        async def filter_browser_tools(schemas: Any, **kwargs: Any) -> Any:
            browser_labels.append(kwargs.get("session_labels"))
            return schemas

        monkeypatch.setattr(agy_bridge, "_BRIDGE_ROOT", tmp_path / "agy-bridges")
        monkeypatch.setattr(runner_app, "_session_labels_for_runner_spawn", labels)
        monkeypatch.setattr(runner_app, "_auto_create_antigravity_terminal", skip_auto_create)
        monkeypatch.setattr(
            browser_agent_tools, "filter_native_relay_browser_tools", filter_browser_tools
        )
    stream_finished = asyncio.Event()
    harness_client = _ScriptedHarnessClient([], stream_finished=stream_finished)
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        # POST /v1/sessions seeds _session_spec_cache so the turn path can
        # resolve the harness and decide whether to suppress turn status.
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        # Native session creation may try to auto-create a terminal. This
        # fixture intentionally has no real terminal registry / workspace, so
        # that setup path can enqueue ``session.status: failed`` before the
        # message turn under test. Drain creation-time events so the assertion
        # below isolates only the runner turn lifecycle around POST /events.
        queue = _session_event_queues_ref.get(session_id)
        assert queue is not None, (
            f"session creation must initialize the per-session event queue "
            f"for {session_id!r}; missing means the turn-status publish had "
            f"nowhere to land."
        )
        while not queue.empty():
            queue.get_nowait()

        msg_resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "test"}],
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert msg_resp.status_code in (200, 202), msg_resp.text

        if harness != "claude-native":
            # Wait until the background injection task drains its scripted
            # empty stream. If the runner still owns terminal-backed status,
            # this is where the invalid ``idle`` edge appears.
            await asyncio.wait_for(stream_finished.wait(), timeout=1.0)

            # Let the task resume after stream exhaustion and publish its
            # terminal lifecycle edge before the queue is drained below.
            await asyncio.sleep(0)

        # Drain BEFORE deleting: DELETE removes the queue. By this point both
        # the synchronous turn-start edge and the async turn-end edge have run.
        statuses: list[str] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict) and item.get("type") == "session.status":
                statuses.append(item.get("status"))

        # DELETE cancels the background turn so it can't outlive the test.
        await client.delete(f"/v1/sessions/{session_id}")

    if harness == "antigravity-native":
        assert browser_labels == [relay_labels]
    assert statuses == expected_statuses, (
        f"harness={harness}: expected runner turn lifecycle statuses "
        f"{expected_statuses!r}, got {statuses!r}. Claude-native must rely "
        f"fully on the PTY watcher, Codex-native must keep only the runner "
        f"running edge, and non-terminal harnesses must keep the full runner "
        f"lifecycle source."
    )


@pytest.mark.asyncio
async def test_events_interrupt_on_native_session_503_skips_cleanup_when_inject_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` interrupt returns 503 and skips cleanup when
    ``inject_interrupt`` can't reach tmux.

    Sister to the happy-path test. The contract is: if the runner
    can't actually deliver Escape (e.g. tmux pane gone, bridge dir
    not yet advertised), it must not (a) persist any
    ``[System: interrupted]`` marker (native never appends one — this
    also confirms the 503 early-return doesn't) and (b) publish
    ``session.status: idle`` — that would lie to the web UI ("we
    stopped it") while Claude keeps generating. The right signal is a
    503 so the caller can surface a failure (the spinner staying is
    correct).

    This was previously pinned by an AP-side test
    (``..._skips_idle_publish_on_runner_failure``); after the
    refactor the responsibility lives on the runner, so the
    invariant is pinned here.
    """
    from omnigent.runner.app import _session_event_queues_ref, _session_histories_ref
    from omnigent.spec.types import ExecutorSpec

    def _fake_inject(bridge_dir: Any, *, timeout_s: float) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, timeout_s
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(claude_native_bridge, "inject_interrupt", _fake_inject)

    native_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
    )

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "57ac398df7e3972b95ddba8d6109f396",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        int_resp = await client.post(
            "/v1/sessions/57ac398df7e3972b95ddba8d6109f396/events",
            json={"type": "interrupt"},
        )

        captured_history = list(_session_histories_ref.get("57ac398df7e3972b95ddba8d6109f396", []))
        queue = _session_event_queues_ref.get("57ac398df7e3972b95ddba8d6109f396")
        assert queue is not None, (
            "Session creation should have initialized the event queue; "
            "the failure path still needs the queue to exist so we can "
            "assert nothing was published into it."
        )
        queued_events: list[dict[str, Any]] = []
        while not queue.empty():
            item = queue.get_nowait()
            if isinstance(item, dict):
                queued_events.append(item)

    # 1) The route must surface the failure as 503 so the caller
    # treats the cancel as not delivered. 204 would let the caller
    # claim success and (e.g.) clear the spinner client-side.
    assert int_resp.status_code == 503, (
        f"Native interrupt with inject_interrupt failure must return "
        f"503; got {int_resp.status_code}: {int_resp.text}"
    )
    body = int_resp.json()
    assert body.get("error") == "claude_native_interrupt_failed", (
        f"503 body must carry the bridge-failure error code; got {body!r}"
    )

    # 2) No [System: interrupted] marker must be persisted. Native never
    # appends one; this additionally guards the failure path against a
    # reorder bug that appended the marker before the 503 early return.
    markers = [
        h
        for h in captured_history
        if h.get("type") == "message"
        and h.get("role") == "user"
        and any("interrupted" in (b.get("text") or "").lower() for b in h.get("content", []))
    ]
    assert markers == [], (
        f"No [System: interrupted] marker should be persisted on the "
        f"inject_interrupt failure path; got {markers!r}. "
        f"If non-empty, _append_cancellation_items fired before the "
        f"503 early return — likely a reordering bug in "
        f"_handle_claude_native_interrupt."
    )

    # 3) No session.status: idle on the failure path. Idle would
    # tell the web UI the cancel landed — the spinner clearing while
    # Claude keeps generating is exactly the misleading state we
    # need to avoid.
    status_idle = [
        e for e in queued_events if e.get("type") == "session.status" and e.get("status") == "idle"
    ]
    assert status_idle == [], (
        f"No session.status: idle should be enqueued when the Escape "
        f"injection failed; got {status_idle!r}. "
        f"If non-empty, _publish_event fired before the 503 early "
        f"return — same reordering concern as the marker."
    )
