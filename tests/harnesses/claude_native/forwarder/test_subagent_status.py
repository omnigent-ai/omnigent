"""Subagent status tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    ClaudeHookRecord,
    record_hook_event,
)
from tests.harnesses.claude_native.forwarder._support import (
    _get_recorded_request,
    _seed_subagent_on_disk,
    _start_recording_server,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["502", "request_error", "read_timeout"])
async def test_production_loop_recovers_child_after_prolonged_transient_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    """The live loop keeps a failed child item pending until AP recovers."""
    caplog.set_level(logging.CRITICAL, logger=forwarder.__name__)
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="main-loop-recovery",
        agent_type="Explore",
        description="main loop transient recovery",
        tool_use_id="toolu_main_loop_recovery",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "main-loop-message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "recover me"}],
                },
            }
        ],
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-main-loop",
            "transcript_path": str(transcript_path),
        },
    )
    child_attempts = 0
    failed_attempts = 0
    delivered_source_ids: list[str] = []
    prolonged_outage = asyncio.Event()
    recovery_gate = asyncio.Event()
    delivered = asyncio.Event()
    recovery_scan = asyncio.Event()
    second_scan = asyncio.Event()
    outage = True
    restart_phase = False
    retry_gate_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal child_attempts, failed_attempts
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        is_batch = isinstance(body, list)
        is_child_item = isinstance(body, dict) and body.get("type") == "external_conversation_item"
        if is_batch or is_child_item:
            child_attempts += 1
            if outage:
                failed_attempts += 1
                if failed_attempts >= 30:
                    prolonged_outage.set()
                    await recovery_gate.wait()
                if failure == "request_error":
                    raise httpx.RequestError("AP unavailable", request=request)
                if failure == "read_timeout":
                    raise httpx.ReadTimeout("AP response lost", request=request)
                return httpx.Response(502, text="bad gateway")
            if is_batch:
                delivered_source_ids.extend(row["data"]["source_id"] for row in body)
            else:
                delivered_source_ids.append(body["data"]["source_id"])
            delivered.set()
            if is_batch:
                return httpx.Response(
                    202,
                    json=[{"queued": False, "item_id": row["data"]["source_id"]} for row in body],
                )
            return httpx.Response(202, json={"queued": False, "item_id": "recovered"})
        if isinstance(body, dict) and body.get("type") == "external_subagent_start":
            return httpx.Response(202, json={"child_session_id": "conv_main_loop_child"})
        return httpx.Response(202, json={})

    original_retry_delay = forwarder._PostRetryTracker.retry_delay_s
    original_pending_prefix = forwarder._PostRetryTracker.has_pending_retry_prefix

    def release_child_backoff(self: forwarder._PostRetryTracker, key: str) -> float | None:
        nonlocal retry_gate_calls
        retry_gate_calls += 1
        if key.startswith(("subagent_batch:", "subagent_item:")):
            return None
        return original_retry_delay(self, key)

    def release_child_pending_prefix(self: forwarder._PostRetryTracker, prefix: str) -> bool:
        if prefix.startswith(("subagent_batch:", "subagent_item:")):
            return False
        return original_pending_prefix(self, prefix)

    monkeypatch.setattr(forwarder._PostRetryTracker, "retry_delay_s", release_child_backoff)
    monkeypatch.setattr(
        forwarder._PostRetryTracker,
        "has_pending_retry_prefix",
        release_child_pending_prefix,
    )

    async def skip_pane_signals(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(forwarder, "_forward_pane_signals", skip_pane_signals)

    async def passthrough_state(**kwargs: Any) -> Any:
        return kwargs["state"]

    monkeypatch.setattr(forwarder, "_forward_available_deltas", passthrough_state)
    monkeypatch.setattr(forwarder, "_forward_available_items", passthrough_state)
    monkeypatch.setattr(forwarder, "_forward_available_status_events", passthrough_state)

    async def skip_cost(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(forwarder, "_forward_session_cost", skip_cost)
    monkeypatch.setattr(forwarder, "_forward_model_from_status", skip_cost)
    original_scan = forwarder._forward_available_subagents

    async def observe_scan(**kwargs: Any) -> forwarder.SubagentForwardState:
        result = await original_scan(**kwargs)
        if restart_phase:
            second_scan.set()
        elif delivered.is_set():
            recovery_scan.set()
        return result

    monkeypatch.setattr(forwarder, "_forward_available_subagents", observe_scan)

    @contextlib.asynccontextmanager
    async def open_mock_client(*_args: Any, **_kwargs: Any) -> Any:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://ap"
        ) as client:
            yield client

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", open_mock_client)

    async def run_forwarder() -> asyncio.Task[None]:
        return asyncio.create_task(
            forwarder.forward_claude_transcript_to_session(
                base_url="http://ap",
                headers={},
                session_id="conv_main_loop_parent",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                start_at_end=False,
                poll_interval_s=0.0,
            )
        )

    task = await run_forwarder()
    try:
        try:
            await asyncio.wait_for(prolonged_outage.wait(), timeout=30.0)
        except TimeoutError as exc:
            raise AssertionError(
                f"child attempts={child_attempts}, retry gate calls={retry_gate_calls}"
            ) from exc
        outage = False
        recovery_gate.set()
        await asyncio.wait_for(delivered.wait(), timeout=10.0)
        await asyncio.wait_for(recovery_scan.wait(), timeout=10.0)
        assert failed_attempts >= 30
        assert delivered_source_ids == ["main-loop-message:0:message"]

        restart_phase = True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        task = await run_forwarder()
        await asyncio.wait_for(second_scan.wait(), timeout=10.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert delivered_source_ids == ["main-loop-message:0:message"]


@pytest.mark.asyncio
async def test_forwarder_ignores_subagent_stop_failure_hook(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A subagent's ``StopFailure`` must not flip the parent session failed.

    Claude Code subagents (spawned via the Agent tool for e.g. Explore)
    inherit the parent's hook settings and write to the same
    ``hooks.jsonl``. A subagent failing must not mark the *parent* turn
    failed — the parent is still running while it awaits the Agent tool
    result. Subagent transcripts live under a ``subagents/`` directory,
    which the forwarder uses to distinguish them from parent events.
    (Running/idle are no longer hook-derived; ``StopFailure`` →
    ``failed`` is the only mapped status left, so this is the surviving
    subagent-skip case.)
    """
    caplog.set_level(logging.INFO, logger=forwarder.__name__)
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    subagent_transcript = tmp_path / "session" / "subagents" / "agent-abc.jsonl"
    subagent_transcript.parent.mkdir(parents=True, exist_ok=True)
    subagent_transcript.write_text("", encoding="utf-8")

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent-session",
            "transcript_path": str(transcript_path),
        },
    )
    # Subagent fails first — this must NOT surface as the parent failing.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": "subagent-session",
            "transcript_path": str(subagent_transcript),
            "error": "server_error",
        },
    )
    # Parent turn fails — this SHOULD surface as the one failed edge.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": "parent-session",
            "transcript_path": str(transcript_path),
        },
    )

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # Exactly one status POST: the parent's failed. The subagent
        # StopFailure (recorded first) must be skipped, so no second
        # status POST ever arrives — the bounded wait below must time out.
        first = await _get_recorded_request(server)
        with pytest.raises(AssertionError):
            await _get_recorded_request(server, timeout_s=0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    context = first["body"]["data"].pop("failure_context")
    assert context["native_session_id"] == "parent-session"
    assert first["body"] == {
        "type": "external_session_status",
        "data": {"status": "failed"},
    }
    observations = [
        r for r in caplog.records if getattr(r, "event_name", None) == "native_failure_observed"
    ]
    assert len(observations) == 1
    attrs = observations[0].attributes
    assert attrs["native_session_id"] == "subagent-session"
    assert attrs["native_parent_session_id"] == "parent-session"
    assert attrs["native_error_category"] == "server_error"
    assert attrs["failure_decision"] == "suppressed"
    assert attrs["suppression_reason"] == "foreign_native_session_id"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subagent_session_id", "subagent_transcript_name", "subagent_fields"),
    [
        # Background subagent: foreign session id, non-``subagents/`` path.
        pytest.param("bg-agent-session", "bg-agent.jsonl", {}, id="background-by-session-id"),
        # In-process subagent: parent's session id and path; only ``agent_id`` marks it.
        pytest.param(
            "parent-session",
            "session.jsonl",
            {
                "agent_id": "a4892977eed616593",
                "agent_type": "general-purpose",
                "error": "unknown",
                "last_assistant_message": 'API Error: 499 {"error_code":"CANCELLED","message":""}',
            },
            id="in-process-by-agent-id",
        ),
    ],
)
async def test_forwarder_ignores_subagent_stop_failure_without_subagents_path(
    tmp_path: Path,
    subagent_session_id: str,
    subagent_transcript_name: str,
    subagent_fields: dict[str, str],
) -> None:
    """
    A subagent's ``StopFailure`` must not flip the parent to ``failed``.

    The subsequent parent ``Stop`` acts as an anchor: the forwarder must
    emit exactly one POST (``idle``), proving it ran and that the
    subagent's ``StopFailure`` was silently skipped.
    """
    bridge_dir = tmp_path / "bridge"
    parent_transcript = tmp_path / "session.jsonl"
    parent_transcript.write_text("", encoding="utf-8")
    subagent_transcript = tmp_path / subagent_transcript_name
    subagent_transcript.write_text("", encoding="utf-8")

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent-session",
            "transcript_path": str(parent_transcript),
        },
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": subagent_session_id,
            "transcript_path": str(subagent_transcript),
            **subagent_fields,
        },
    )
    # Parent turn ends normally — anchor that proves the forwarder ran.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "parent-session",
            "transcript_path": str(parent_transcript),
        },
    )

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        first = await _get_recorded_request(server)
        with pytest.raises(AssertionError):
            await _get_recorded_request(server, timeout_s=0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # If the subagent StopFailure was wrongly forwarded, first would be
    # ``failed``; only the parent's ``idle`` should arrive.
    assert first["body"] == {
        "type": "external_session_status",
        "data": {"status": "idle", "background_task_count": 0, "turn_completed": True},
    }


@pytest.mark.asyncio
async def test_forwarder_parent_stop_failure_not_affected_by_background_session_check(
    tmp_path: Path,
) -> None:
    """
    A ``StopFailure`` carrying the parent's own session id is still
    forwarded as ``failed`` when the session id check is active.
    """
    bridge_dir = tmp_path / "bridge"
    parent_transcript = tmp_path / "session.jsonl"
    parent_transcript.write_text("", encoding="utf-8")

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent-session",
            "transcript_path": str(parent_transcript),
        },
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": "parent-session",
            "transcript_path": str(parent_transcript),
        },
    )

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        first = await _get_recorded_request(server)
        with pytest.raises(AssertionError):
            await _get_recorded_request(server, timeout_s=0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    context = first["body"]["data"].pop("failure_context")
    assert context["native_agent_role"] == "session_agent"
    assert first["body"] == {
        "type": "external_session_status",
        "data": {"status": "failed"},
    }


def test_is_subagent_hook_record_rotation_race(tmp_path: Path) -> None:
    """
    A StopFailure with an old (pre-rotation) parent session id must NOT be
    classified as a subagent when the seen set includes that old id.
    """
    record = ClaudeHookRecord(
        event_cursor=1,
        byte_offset=100,
        event_name="StopFailure",
        claude_session_id="parent-old",
        transcript_path=tmp_path / "session.jsonl",
    )
    # Both old and new ids are seen — old is still a parent id.
    assert not forwarder._is_subagent_hook_record(
        record, parent_claude_session_ids={"parent-old", "parent-new"}
    )
    # Only the new id is seen — old id would be wrongly dropped without
    # the seen set.
    assert forwarder._is_subagent_hook_record(record, parent_claude_session_ids={"parent-new"})


def test_is_subagent_hook_record_empty_seen_set_uses_path(tmp_path: Path) -> None:
    """
    When the seen set is empty (no pin yet), the path check alone decides.
    """
    subagent_path = tmp_path / "session" / "subagents" / "agent-abc.jsonl"
    parent_path = tmp_path / "session.jsonl"

    # Subagent path → True (path check catches it).
    assert forwarder._is_subagent_hook_record(
        ClaudeHookRecord(
            event_cursor=1,
            byte_offset=50,
            event_name="StopFailure",
            claude_session_id="any",
            transcript_path=subagent_path,
        ),
        parent_claude_session_ids=set(),
    )
    # Non-subagent path → False (conservative).
    assert not forwarder._is_subagent_hook_record(
        ClaudeHookRecord(
            event_cursor=2,
            byte_offset=100,
            event_name="StopFailure",
            claude_session_id="any",
            transcript_path=parent_path,
        ),
        parent_claude_session_ids=set(),
    )
    # No path → False (conservative).
    assert not forwarder._is_subagent_hook_record(
        ClaudeHookRecord(
            event_cursor=3,
            byte_offset=150,
            event_name="StopFailure",
            claude_session_id="any",
            transcript_path=None,
        ),
        parent_claude_session_ids=set(),
    )


@pytest.mark.asyncio
async def test_forwarder_ignores_subagent_stop_hook(
    tmp_path: Path,
) -> None:
    """
    A subagent's ``Stop`` must not deliver the parent session as idle.

    Claude Code Task subagents inherit the parent's hook settings and write to
    the same ``hooks.jsonl``. A subagent finishing must NOT post ``idle`` for
    the parent — the parent turn is still running while it awaits the Agent
    tool result, and a parent ``idle`` triggers terminal sub-agent delivery.
    Subagent transcripts live under a ``subagents/`` directory, which the
    forwarder uses to skip them. We record a subagent ``Stop`` ahead of the
    parent ``Stop``: the one and only idle POST must be the parent's.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    subagent_transcript = tmp_path / "session" / "subagents" / "agent-abc.jsonl"
    subagent_transcript.parent.mkdir(parents=True, exist_ok=True)
    subagent_transcript.write_text("", encoding="utf-8")

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent-session",
            "transcript_path": str(transcript_path),
        },
    )
    # Subagent stops first — this must NOT surface as the parent going idle.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "subagent-session",
            "transcript_path": str(subagent_transcript),
        },
    )
    # Parent turn ends — this SHOULD surface as the one idle edge.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "parent-session",
            "transcript_path": str(transcript_path),
        },
    )

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # Exactly one status POST: the parent's idle. The subagent ``Stop``
        # (recorded first) must be skipped, so no second status POST arrives —
        # the bounded wait below must time out.
        first = await _get_recorded_request(server)
        with pytest.raises(AssertionError):
            await _get_recorded_request(server, timeout_s=0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert first["body"] == {
        "type": "external_session_status",
        "data": {"status": "idle", "background_task_count": 0, "turn_completed": True},
    }


@pytest.mark.parametrize("supports_idle", [True, False], ids=["new-server", "old-server"])
async def test_subagent_idle_observation_preserves_timing_and_deduplication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    supports_idle: bool,
) -> None:
    """The same five-second gap emits once, resets on activity, and survives restart."""
    now = 1000.0
    monkeypatch.setattr(
        forwarder, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.touch()
    child_path = _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="idle-worker",
        agent_type="Explore",
        description="long-running task",
        tool_use_id="toolu_idle",
    )
    state = forwarder.SubagentForwardState(
        subagents={
            "idle-worker": forwarder.SubagentEntry(
                subagent_id="idle-worker", child_conversation_id="conv_child"
            )
        }
    )
    status_events: list[dict[str, Any]] = []
    capability = forwarder._SubagentStatusCapability()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/sessions/conv_child/events"
        body = json.loads(request.content)
        if isinstance(body, list):
            return httpx.Response(202, json=[{"item_id": "item"} for _ in body])
        status_events.append(body)
        if body["type"] == "subagent.status" and not supports_idle:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "invalid_input",
                        "message": "Unknown event type: 'subagent.status'. Allowed types: []",
                    }
                },
            )
        return httpx.Response(202, json={"queued": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:

        async def tick() -> None:
            nonlocal state
            state = await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=state,
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(),
                item_retry_tracker=forwarder._PostRetryTracker(),
                status_retry_tracker=forwarder._PostRetryTracker(),
                status_capability=capability,
            )

        await tick()
        assert status_events == []  # No idle observation before the first activity.
        for cycle in range(2):
            with child_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "isSidechain": True,
                            "type": "assistant",
                            "uuid": f"message-{cycle}",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": f"working {cycle}"}],
                            },
                        }
                    )
                    + "\n"
                )
            await tick()
            assert status_events[-1] == {
                "type": "external_session_status",
                "data": {"status": "running"},
            }
            now += forwarder._SUBAGENT_IDLE_THRESHOLD_S
            await tick()
            count = len(status_events)
            assert count == cycle * 2 + 1
            now += 0.001
            await tick()
            if supports_idle or cycle == 0:
                count += 1
                assert status_events[-1] == {"type": "subagent.status", "data": {"idle": True}}
            await tick()
            state = forwarder._read_subagent_forward_state(bridge_dir)
            await tick()
            assert len(status_events) == count


@pytest.mark.parametrize("ending", ["reply", "handback", "interrupt"])
async def test_subagent_idle_observation_waits_out_an_open_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """
    An open tool step keeps the child running past the short gap; a turn end restores it.

    A message a hook then blocks from the child does not reopen its turn.
    """
    now = 1000.0
    monkeypatch.setattr(
        forwarder, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.touch()
    child_path = _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="tool-worker",
        agent_type="Explore",
        description="long-running tool",
        tool_use_id="toolu_worker",
    )
    state = forwarder.SubagentForwardState(
        subagents={
            "tool-worker": forwarder.SubagentEntry(
                subagent_id="tool-worker", child_conversation_id="conv_child"
            )
        }
    )
    statuses: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if isinstance(body, list):
            return httpx.Response(202, json=[{"item_id": "item"} for _ in body])
        statuses.append("idle" if body["type"] == "subagent.status" else body["data"]["status"])
        return httpx.Response(202, json={"queued": False})

    def append(record_type: str, uuid: str, content: list[dict[str, Any]]) -> None:
        with child_path.open("a", encoding="utf-8") as handle:
            message = {"role": record_type, "content": content}
            record = {"isSidechain": True, "type": record_type, "uuid": uuid, "message": message}
            handle.write(json.dumps(record) + "\n")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:

        async def tick() -> None:
            nonlocal state
            state = await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=state,
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(),
                item_retry_tracker=forwarder._PostRetryTracker(),
                status_retry_tracker=forwarder._PostRetryTracker(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

        tool_use = {"type": "tool_use", "id": "toolu_bash", "name": "Bash", "input": {}}
        append("assistant", "call", [tool_use])
        await tick()
        now += forwarder._SUBAGENT_IDLE_THRESHOLD_S + 1
        await tick()
        tool_result = {"type": "tool_result", "tool_use_id": "toolu_bash", "content": "ok"}
        append("user", "result", [tool_result])
        await tick()
        now += forwarder._SUBAGENT_IDLE_THRESHOLD_S + 1
        state = forwarder._read_subagent_forward_state(bridge_dir)
        await tick()
        assert statuses == ["running"]
        now += forwarder._SUBAGENT_MID_TURN_IDLE_THRESHOLD_S
        await tick()
        assert statuses == ["running", "idle"]

        if ending == "reply":
            append("assistant", "reply", [{"type": "text", "text": "done"}])
        elif ending == "handback":
            handback = {"type": "tool_use", "id": "toolu_back", "name": "SubagentHandback"}
            append("assistant", "handback", [{**handback, "input": {"message": "done"}}])
            await tick()
            delivered = {"type": "tool_result", "tool_use_id": "toolu_back", "content": "ok"}
            append("user", "handback-result", [delivered])
        else:
            interrupt = "[Request interrupted by user for tool use]"
            append("user", "interrupt", [{"type": "text", "text": interrupt}])
        await tick()
        now += forwarder._SUBAGENT_IDLE_THRESHOLD_S + 1
        await tick()
        assert statuses == ["running", "idle", "running", "idle"]

        blocked = 'Blocked\n\nOriginal prompt: <agent-message from="lead">Recheck</agent-message>'
        with child_path.open("a", encoding="utf-8") as handle:
            record = {"isSidechain": True, "type": "system", "uuid": "blocked"}
            content = f"UserPromptSubmit operation blocked by hook:\n{blocked}"
            handle.write(json.dumps({**record, "content": content}) + "\n")
        await tick()
        now += forwarder._SUBAGENT_IDLE_THRESHOLD_S + 1
        await tick()
        assert statuses == ["running", "idle", "running", "idle", "running", "idle"]


@pytest.mark.parametrize("child_writes_again", [True, False], ids=["continues", "never-writes"])
async def test_subagent_carried_across_rotation_settles_in_its_original_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_writes_again: bool
) -> None:
    """A child that outlives ``/clear`` keeps reporting to its chat until a lull settles it."""
    now = 1000.0
    monkeypatch.setattr(
        forwarder, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )
    bridge_dir = tmp_path / "bridge"
    old_transcript = tmp_path / "old.jsonl"
    old_transcript.touch()
    tool_use = {"type": "tool_use", "id": "toolu_sleep", "name": "Bash", "input": {}}
    _seed_subagent_on_disk(
        transcript_path=old_transcript,
        subagent_id="worker",
        agent_type="Explore",
        description="background check",
        tool_use_id="toolu_worker",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "call",
                "message": {"role": "assistant", "content": [tool_use]},
            }
        ],
    )
    state = forwarder.SubagentForwardState(
        subagents={
            "worker": forwarder.SubagentEntry(
                subagent_id="worker", child_conversation_id="conv_child"
            )
        }
    )
    posts: list[tuple[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        posts.append((request.url.path, body))
        if isinstance(body, list):
            return httpx.Response(202, json=[{"item_id": "item"} for _ in body])
        return httpx.Response(202, json={"queued": False})

    def statuses() -> list[str]:
        return [
            "idle" if body["type"] == "subagent.status" else body["data"]["status"]
            for _path, body in posts
            if isinstance(body, dict)
        ]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:

        async def tick(transcript_path: Path) -> None:
            nonlocal state
            state = await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=state,
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(),
                item_retry_tracker=forwarder._PostRetryTracker(),
                status_retry_tracker=forwarder._PostRetryTracker(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

        await tick(old_transcript)
        assert statuses() == ["running"]

        assert state.subagents["worker"].byte_offset > 0
        forwarder._write_subagent_forward_state(bridge_dir, state)
        state = await forwarder._carry_subagents_across_rotation(bridge_dir)
        assert state.subagents["worker"].byte_offset == 0
        assert forwarder._read_subagent_forward_state(bridge_dir) == state
        new_transcript = tmp_path / "new.jsonl"
        new_transcript.touch()
        if child_writes_again:
            child_path = tmp_path / "new" / "subagents" / "agent-worker.jsonl"
            child_path.parent.mkdir(parents=True)
            records = [
                {
                    "isSidechain": True,
                    "type": "user",
                    "uuid": "result",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_sleep", "content": "ok"}
                        ],
                    },
                },
                {
                    "isSidechain": True,
                    "type": "assistant",
                    "uuid": "reply",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "The background check passed."}],
                    },
                },
            ]
            child_path.write_text("".join(json.dumps(record) + "\n" for record in records))
        await tick(new_transcript)
        assert {path for path, _body in posts} == {"/v1/sessions/conv_child/events"}
        assert ("The background check passed." in json.dumps(posts)) is child_writes_again

        now += forwarder._SUBAGENT_IDLE_THRESHOLD_S + 1
        await tick(new_transcript)
        if not child_writes_again:
            assert statuses() == ["running"]
            now += forwarder._SUBAGENT_MID_TURN_IDLE_THRESHOLD_S
            await tick(new_transcript)
        assert statuses() == ["running", "idle"]


async def test_subagent_idle_unsupported_cache_covers_other_children(tmp_path: Path) -> None:
    """One old-server rejection suppresses other children's idle events, not failures."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.touch()
    bridge_dir = tmp_path / "bridge"
    capability = forwarder._SubagentStatusCapability()
    state = forwarder.SubagentForwardState(subagents={})
    events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        events.append(body)
        if body["type"] == "subagent.status":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "invalid_input",
                        "message": "Unknown event type: 'subagent.status'. Allowed types: []",
                    }
                },
            )
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for child_id in ("first", "second", "failed"):
            _seed_subagent_on_disk(
                transcript_path=transcript_path,
                subagent_id=child_id,
                agent_type="Explore",
                description="worker",
                tool_use_id=f"toolu_{child_id}",
            )
            state.subagents[child_id] = forwarder.SubagentEntry(
                subagent_id=child_id,
                child_conversation_id=f"conv_{child_id}",
                last_activity_ts=time.time() - 60,
                last_status="running",
                delivery_error="lost output" if child_id == "failed" else None,
            )
            state = await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=state,
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(),
                item_retry_tracker=forwarder._PostRetryTracker(),
                status_retry_tracker=forwarder._PostRetryTracker(),
                status_capability=capability,
            )
    assert events == [
        {"type": "subagent.status", "data": {"idle": True}},
        {"type": "external_session_status", "data": {"status": "failed", "output": "lost output"}},
    ]


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (400, {"error": {"code": "invalid_input", "message": "Invalid idle payload"}}),
        (400, {"error": {"code": "invalid_input", "message": "Unknown event type: 'other'."}}),
        (400, {"error": {"code": "invalid_input", "message": None}}),
        (400, ["malformed error"]),
        (400, "not json"),
        (401, {"error": {"code": "unauthorized"}}),
        (403, {"error": {"code": "forbidden"}}),
        (503, {"error": {"code": "unavailable"}}),
    ],
)
async def test_subagent_idle_other_errors_are_not_suppressed(status: int, payload: Any) -> None:
    """A malformed request, auth failure, or outage must still reach normal retry handling."""
    events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        events.append(json.loads(request.content))
        if isinstance(payload, str):
            return httpx.Response(status, text=payload)
        return httpx.Response(status, json=payload)

    capability = forwarder._SubagentStatusCapability()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(2):
            with pytest.raises(httpx.HTTPStatusError):
                await capability.post_idle(client, session_id="conv_child")
    assert events == [{"type": "subagent.status", "data": {"idle": True}}] * 2


@pytest.mark.parametrize("previous_status", ["running", "idle", "failed"])
async def test_subagent_idle_observation_retries_and_resumes_existing_checkpoint(
    tmp_path: Path, previous_status: str
) -> None:
    """Only successful delivery advances dedupe; an idle checkpoint stays deduped."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.touch()
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="idle-worker",
        agent_type="Explore",
        description="long-running task",
        tool_use_id="toolu_idle",
    )
    forwarder._write_subagent_forward_state(
        bridge_dir,
        forwarder.SubagentForwardState(
            subagents={
                "idle-worker": forwarder.SubagentEntry(
                    subagent_id="idle-worker",
                    child_conversation_id="conv_child",
                    last_activity_ts=time.time() - 60,
                    last_status=previous_status,
                )
            }
        ),
    )
    state = forwarder._read_subagent_forward_state(bridge_dir)
    attempts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content))
        return httpx.Response(503 if len(attempts) == 1 else 202, json={})

    tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for tick in range(3):
            state = await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=state,
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(),
                item_retry_tracker=forwarder._PostRetryTracker(),
                status_retry_tracker=tracker,
            )
            if tick == 0 and previous_status != "idle":
                assert state.subagents["idle-worker"].last_status == previous_status
                assert forwarder._read_subagent_forward_state(bridge_dir) == state

    assert attempts == (
        []
        if previous_status == "idle"
        else [{"type": "subagent.status", "data": {"idle": True}}] * 2
    )
    assert state.subagents["idle-worker"].last_status == "idle"


@pytest.mark.asyncio
async def test_transient_subagent_502_stays_pending_past_batch_budget(
    tmp_path: Path,
) -> None:
    """A child item stays pending past twelve attempts and recovers."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    subagent_id = "recoverable-502"
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id=subagent_id,
        agent_type="Explore",
        description="temporary outage",
        tool_use_id="toolu_recoverable_502",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "recoverable-message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "recoverable output"}],
                },
            }
        ],
    )
    state = forwarder.SubagentForwardState(
        subagents={
            subagent_id: forwarder.SubagentEntry(
                subagent_id=subagent_id,
                child_conversation_id="conv_recoverable_502",
            )
        }
    )
    outage = True
    batch_attempts = 0
    item_attempts = 0
    delivered: list[str] = []
    statuses: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal batch_attempts, item_attempts
        body = json.loads(request.content.decode("utf-8"))
        if isinstance(body, list):
            batch_attempts += 1
            if outage:
                return httpx.Response(502, text="bad gateway")
            delivered.extend(row["data"]["source_id"] for row in body)
            return httpx.Response(
                202,
                json=[{"queued": False, "item_id": row["data"]["source_id"]} for row in body],
            )
        if body.get("type") == "external_conversation_item":
            item_attempts += 1
            if outage:
                return httpx.Response(502, text="bad gateway")
            delivered.append(body["data"]["source_id"])
            return httpx.Response(202, json={"queued": False, "item_id": "recovered"})
        if body.get("type") in {"external_session_status", "subagent.status"}:
            statuses.append(body["data"])
        return httpx.Response(202, json={})

    tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(24):
            state = await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=state,
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                item_retry_tracker=tracker,
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            )
        assert batch_attempts == forwarder._SUBAGENT_BATCH_MAX_TRANSIENT_ATTEMPTS
        assert item_attempts == 13
        assert delivered == []
        entry = state.subagents[subagent_id]
        assert entry.byte_offset == 0
        assert entry.seen_source_ids == ()
        assert entry.delivery_error is None
        assert not (bridge_dir / "dead_letter.jsonl").exists()
        state = forwarder._read_subagent_forward_state(bridge_dir)
        tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
        outage = False
        state = await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=state,
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )

    assert delivered == ["recoverable-message:0:message"]
    entry = state.subagents[subagent_id]
    assert entry.seen_source_ids == ("recoverable-message:0:message",)
    assert entry.delivery_error is None
    assert all(status.get("status") != "failed" for status in statuses)


@pytest.mark.asyncio
async def test_subagent_client_gets_a_longer_post_timeout_than_the_live_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Child-history batches get more time than latency-sensitive live posts."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    recorded_timeouts: list[httpx.Timeout] = []
    both_clients_opened = asyncio.Event()

    @contextlib.asynccontextmanager
    async def open_mock_client(*_args: Any, **kwargs: Any) -> Any:
        recorded_timeouts.append(kwargs["timeout"])
        if len(recorded_timeouts) >= 2:
            both_clients_opened.set()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(202, json={})),
            base_url="http://ap",
        ) as client:
            yield client

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", open_mock_client)
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url="http://ap",
            headers={},
            session_id="conv_parent",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(both_clients_opened.wait(), timeout=2.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    live_timeout, subagent_timeout = recorded_timeouts
    assert live_timeout.read == 10.0
    assert subagent_timeout.read == 30.0


@pytest.mark.asyncio
async def test_parent_output_forwards_while_child_history_is_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stuck child request cannot prevent the next live parent poll."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="blocked-child",
        agent_type="Explore",
        description="blocked history",
        tool_use_id="toolu_blocked_child",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "blocked-child-item",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "old output"}],
                },
            }
        ],
    )
    forwarder._write_subagent_forward_state(
        bridge_dir,
        forwarder.SubagentForwardState(
            subagents={
                "blocked-child": forwarder.SubagentEntry(
                    subagent_id="blocked-child",
                    child_conversation_id="conv_blocked_child",
                )
            }
        ),
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    child_request_started = asyncio.Event()
    release_child = asyncio.Event()
    parent_item_forwarded = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if isinstance(body, list):
            child_request_started.set()
            await release_child.wait()
            return httpx.Response(
                202,
                json=[
                    {"queued": False, "item_id": f"item-{index}"} for index, _ in enumerate(body)
                ],
            )
        if (
            request.url.path == "/v1/sessions/conv_parent/events"
            and isinstance(body, dict)
            and body.get("type") == "external_conversation_item"
        ):
            parent_item_forwarded.set()
        return httpx.Response(202, json={})

    @contextlib.asynccontextmanager
    async def open_mock_client(*_args: Any, **_kwargs: Any) -> Any:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://ap"
        ) as client:
            yield client

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", open_mock_client)
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url="http://ap",
            headers={},
            session_id="conv_parent",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        await asyncio.wait_for(child_request_started.wait(), timeout=2.0)
        with transcript_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "fresh-parent-item",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "fresh output"}],
                        },
                    }
                )
                + "\n"
            )
        await asyncio.wait_for(parent_item_forwarded.wait(), timeout=1.0)
    finally:
        release_child.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
