"""Settlement tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    ClaudeTranscriptItem,
    prepare_bridge_dir,
    record_hook_event,
)
from tests.harnesses.claude_native.forwarder.test_failure_telemetry import (
    _append_transcript,
    _poll_hooks,
    _poll_transcript,
)
from tests.harnesses.claude_native.test_claude_native_bridge import _read_native_user


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata_prefix", [False, True])
async def test_partial_transcript_tail_does_not_promote_pending_settle(
    tmp_path: Path, metadata_prefix: bool
) -> None:
    """An incomplete final record is not quiescence and must not become a scheduled wake."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    prefix = (
        json.dumps(
            {
                "type": "assistant",
                "uuid": "before-tail",
                "message": {"role": "assistant", "content": "Entering the worktree"},
            }
        )
        + "\n"
    )
    tail = (
        json.dumps(
            {
                "type": "assistant",
                "uuid": "final-tail",
                "message": {"role": "assistant", "content": "Entered the worktree"},
            }
        )
        + "\n"
    )
    split_at = len(tail) // 2
    metadata = json.dumps({"type": "progress"}) + "\n" if metadata_prefix else ""
    transcript_path.write_text(prefix + metadata + tail[:split_at], encoding="utf-8")
    byte_offset = len(prefix.encode("utf-8"))
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=1,
        byte_offset=byte_offset,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, byte_offset),
        current_response_id="current-turn",
        seen_source_ids=("before-tail:0:message",),
        settled_response_id="older-turn",
        pending_settled_response_id="current-turn",
        pending_settled_at=123.0,
    )
    forwarder._write_forward_state(bridge_dir, state)
    posted_items: list[dict[str, Any]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        """Record conversation items without substituting transcript parsing or file reads."""
        payload = json.loads(request.content)
        if payload["type"] == "external_conversation_item":
            posted_items.append(payload["data"])
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handle_request), base_url="http://test"
    ) as client:
        dedupe = forwarder._ForwardDedupeState()

        async def _poll(
            current_state: forwarder.TranscriptForwardState,
        ) -> forwarder.TranscriptForwardState:
            """Forward one real transcript batch with the shared settle latch."""
            return await forwarder._forward_available_items(
                client=client,
                session_id="conv_partial_tail",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=current_state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
            )

        waiting = await _poll(state)
        expected_offset = len((prefix + metadata).encode("utf-8"))
        assert waiting == replace(
            state,
            line_cursor=1 + int(metadata_prefix),
            byte_offset=expected_offset,
            cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(
                transcript_path, expected_offset
            ),
        )
        assert dedupe.pending_settled_response_id == "current-turn"
        assert dedupe.pending_settled_at == 123.0
        assert dedupe.settled_response_id == "older-turn"
        assert not posted_items
        with transcript_path.open("a", encoding="utf-8") as handle:
            handle.write(tail[split_at:])
        completed = await _poll(waiting)
        assert completed.byte_offset == transcript_path.stat().st_size
        assert completed.pending_settled_response_id == "current-turn"
        settled = await _poll(completed)
        assert settled.pending_settled_response_id is None
        assert settled.pending_settled_at is None
        assert settled.settled_response_id == "current-turn"
        assert forwarder._read_forward_state(bridge_dir) == settled

    assert len(posted_items) == 1
    assert posted_items[0]["item_type"] == "message"
    assert posted_items[0]["source_id"] == "final-tail:0:message"
    assert posted_items[0]["response_id"] == "current-turn"


@pytest.mark.asyncio
async def test_missing_transcript_persists_new_pending_settle(tmp_path: Path) -> None:
    """A Stop received during relocation stays durable without falsely settling its turn."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(json.dumps({"type": "progress"}) + "\n", encoding="utf-8")
    byte_offset = transcript_path.stat().st_size
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=1,
        byte_offset=byte_offset,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, byte_offset),
        current_response_id="current-turn",
        settled_response_id="older-turn",
    )
    forwarder._write_forward_state(bridge_dir, state)
    os.replace(transcript_path, tmp_path / "relocated.jsonl")
    dedupe = forwarder._ForwardDedupeState(pending_settled_response_id="current-turn")

    def _unexpected_request(request: httpx.Request) -> httpx.Response:
        """A missing transcript cannot produce conversation item posts."""
        raise AssertionError(f"Unexpected POST to {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_unexpected_request), base_url="http://test"
    ) as client:
        waiting = await forwarder._forward_available_items(
            client=client,
            session_id="conv_missing_stop",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=dedupe,
        )

    assert waiting == replace(state, pending_settled_response_id="current-turn")
    assert forwarder._read_forward_state(bridge_dir) == waiting
    assert dedupe.pending_settled_response_id == "current-turn"
    assert dedupe.settled_response_id == "older-turn"


def test_transcript_forward_state_persists_settled_response_id(tmp_path: Path) -> None:
    """
    The turn-settle latch survives a forwarder restart via the cursor file.

    A restart inside a scheduled-wake gap must still mark the wake; a
    pre-latch state file (no ``settled_response_id`` key) loads as None.
    """
    bridge_dir = prepare_bridge_dir("conv_x", bridge_id="b2", workspace=tmp_path)
    transcript = tmp_path / "session.jsonl"
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript,
        line_cursor=3,
        byte_offset=64,
        current_response_id="resp_a",
        settled_response_id="resp_a",
        pending_settled_response_id="resp_b",
        pending_settled_at=123.0,
    )
    forwarder._write_forward_state(bridge_dir, state)
    loaded = forwarder._read_forward_state(bridge_dir)
    assert loaded is not None
    assert loaded.settled_response_id == "resp_a"
    assert loaded.pending_settled_response_id == "resp_b"
    assert loaded.pending_settled_at == 123.0

    raw = json.loads((bridge_dir / forwarder._FORWARDER_STATE_FILE).read_text("utf-8"))
    del raw["settled_response_id"]
    del raw["pending_settled_at"]
    (bridge_dir / forwarder._FORWARDER_STATE_FILE).write_text(json.dumps(raw), "utf-8")
    legacy = forwarder._read_forward_state(bridge_dir)
    assert legacy is not None
    assert legacy.settled_response_id is None
    assert legacy.pending_settled_at is None


def test_promote_pending_settle_waits_for_turn_quiescence(tmp_path: Path) -> None:
    """
    A pending settle activates only once its turn has no output in flight.

    The turn's final message can surface after its Stop edge — promoting
    while that batch still
    carries the turn's output would mis-read the tail as a scheduled
    wake and split the answer into a phantom new turn.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    dedupe = forwarder._ForwardDedupeState()
    dedupe.pending_settled_response_id = "resp_a"
    dedupe.pending_settled_at = 123.0
    tail = ClaudeTranscriptItem(
        source_id="s1:0:message",
        item_type="message",
        data={"role": "assistant", "content": [{"type": "output_text", "text": "tail"}]},
        response_id="resp_a",
    )
    assert (
        forwarder._promote_pending_settle(
            dedupe, [tail], transcript_path=transcript_path, byte_offset=0
        )
        is False
    )
    assert dedupe.settled_response_id is None
    assert dedupe.pending_settled_response_id == "resp_a"

    # A late tool result also defers: it can surface EARLIER than the
    # assistant tail, and promoting on it would mis-mark that tail.
    late_result = ClaudeTranscriptItem(
        source_id="s2:0:function_call_output",
        item_type="function_call_output",
        data={"call_id": "c1", "output": "done"},
        response_id="resp_a",
    )
    assert (
        forwarder._promote_pending_settle(
            dedupe, [late_result], transcript_path=transcript_path, byte_offset=0
        )
        is False
    )
    assert dedupe.pending_settled_response_id == "resp_a"

    # Items for OTHER turns don't defer; a truly quiet batch promotes.
    other = ClaudeTranscriptItem(
        source_id="s3:0:message",
        item_type="message",
        data={"role": "assistant", "content": [{"type": "output_text", "text": "hi"}]},
        response_id="resp_b",
    )
    assert (
        forwarder._promote_pending_settle(
            dedupe, [other], transcript_path=transcript_path, byte_offset=0
        )
        is True
    )
    assert dedupe.settled_response_id == "resp_a"
    assert dedupe.pending_settled_response_id is None
    assert dedupe.pending_settled_at is None

    # Idempotent once promoted.
    assert (
        forwarder._promote_pending_settle(
            dedupe, [], transcript_path=transcript_path, byte_offset=0
        )
        is False
    )


@pytest.mark.parametrize("retry_mode", ["none", "same_process", "restart"])
@pytest.mark.parametrize("settle_restart", [False, True])
@pytest.mark.parametrize("hook_event", ["Stop", "StopFailure"])
@pytest.mark.asyncio
async def test_scheduled_wake_forwards_marker_under_a_new_turn_id(
    tmp_path: Path, retry_mode: str, settle_restart: bool, hook_event: str
) -> None:
    """
    The full wake pipeline: settle → quiet-poll promote → marked new turn.

    Poll 1 forwards a turn and its Stop edge records the pending settle.
    A restart before the next transcript poll must retain it. Poll 2
    is quiet and promotes the settle, persisting it. Poll 3 sees new
    assistant entries — a cron firing writes no user entry — and must POST
    the scheduled-wake marker ahead of the resumed output, all under a new
    response id.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "iter-one",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Iteration 1: all green."}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=0,
        byte_offset=0,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, 0),
    )
    requests: list[dict[str, Any]] = []
    failed_marker = False

    def _handle_request(request: httpx.Request) -> httpx.Response:
        nonlocal failed_marker
        """
        Accept every forwarder POST, recording its payload.

        :param request: Outbound HTTP request from the forwarder.
        :returns: HTTP 202 for the mock Omnigent endpoint.
        """
        payload = json.loads(request.content.decode("utf-8"))
        assert isinstance(payload, dict)
        requests.append(payload)
        if (
            retry_mode != "none"
            and not failed_marker
            and payload["type"] == "external_conversation_item"
            and payload["data"]["item_data"].get("role") == "user"
        ):
            failed_marker = True
            return httpx.Response(503)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handle_request)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        dedupe = forwarder._ForwardDedupeState()
        after_turn = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=dedupe,
        )
        turn_one_id = after_turn.current_response_id
        assert turn_one_id is not None

        # Restart after hook acknowledgement, before any transcript checkpoint.
        record_hook_event(
            bridge_dir, {"hook_event_name": hook_event, "error_details": "Synthetic refusal"}
        )
        hooks = await forwarder._forward_available_status_events(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            state=forwarder.HookForwardState(event_cursor=0, byte_offset=0),
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=dedupe,
            task_subjects={},
            task_statuses={},
            task_order=[],
            response_id=turn_one_id,
        )
        assert hooks.event_cursor == 1
        if settle_restart:
            after_turn = forwarder._read_forward_state(bridge_dir)
            assert after_turn is not None
            assert after_turn.pending_settled_response_id == turn_one_id
            dedupe = forwarder._ForwardDedupeState()
        quiet = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=after_turn,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=dedupe,
        )
        assert dedupe.settled_response_id == turn_one_id
        assert quiet.settled_response_id == turn_one_id

        # A cron firing appends assistant output with NO user entry.
        with transcript_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "iter-two",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Iteration 2: still green."}],
                        },
                    }
                )
                + "\n"
            )
        requests.clear()
        after_wake = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=quiet,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=dedupe,
        )
        if retry_mode != "none":
            persisted = forwarder._read_forward_state(bridge_dir)
            assert persisted is not None
            assert persisted.current_response_id == turn_one_id
            assert persisted.line_cursor == quiet.line_cursor
            assert after_wake.current_response_id == turn_one_id
            if retry_mode == "restart":
                dedupe = forwarder._ForwardDedupeState()
                after_wake = persisted
            await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=after_wake,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=dedupe,
            )

    # No status POST: the transcript path publishes none (Claude's status file
    # owns the badge). The wake is observable entirely in the items — a fresh
    # turn id plus the marker ahead of the resumed output.
    assert [request["type"] for request in requests] == ["external_conversation_item"] * len(
        requests
    )
    items = [r["data"] for r in requests if r["type"] == "external_conversation_item"]
    if retry_mode != "none":
        assert items[0]["source_id"] == items[1]["source_id"]
        items = items[1:]
    wake_turn_id = items[0]["response_id"]
    assert wake_turn_id != turn_one_id
    assert [item["item_data"]["role"] for item in items] == ["user", "assistant"]
    assert items[0]["item_data"]["content"] == [
        {"type": "input_text", "text": "[System: scheduled prompt fired]"}
    ]
    assert {item["response_id"] for item in items} == {wake_turn_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("after_stop", [False, True])
async def test_peer_input_uses_stop_time_when_observed_on_later_polls(
    tmp_path: Path, queued: bool, restart: bool, after_stop: bool
) -> None:
    """Only input timestamped after Stop opens a peer turn, including after restart."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    state = forwarder.TranscriptForwardState(
        transcript_path, 0, byte_offset=0, current_response_id="previous"
    )
    forwarder._write_forward_state(bridge_dir, state)
    requests: list[dict[str, Any]] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle_request), base_url="http://test"
    ) as client:
        dedupe = forwarder._ForwardDedupeState()
        record_hook_event(bridge_dir, {"hook_event_name": "Stop"})
        await _poll_hooks(
            client, bridge_dir, forwarder.HookForwardState(0, byte_offset=0), dedupe, "previous"
        )
        assert dedupe.pending_settled_response_id == "previous"
        assert dedupe.settled_response_id is None
        assert dedupe.pending_settled_at is not None
        _read_native_user(
            tmp_path,
            '<agent-message from="reviewer">Done</agent-message>',
            queued="task-notification" if queued else None,
            timestamp=datetime.fromtimestamp(
                dedupe.pending_settled_at + (1 if after_stop else -1), UTC
            ).isoformat(),
            isMeta=True,
            origin={"kind": "peer", "handback": True, "senderTaskId": "agent-1"},
        )
        requests.clear()
        if restart:
            state = forwarder._read_forward_state(bridge_dir)
            assert state is not None
            assert state.pending_settled_at == dedupe.pending_settled_at
            dedupe = forwarder._ForwardDedupeState()
        if after_stop:
            state = await _poll_transcript(client, bridge_dir, state, dedupe)
            assert state.current_response_id != "previous"
            if restart:
                state = forwarder._read_forward_state(bridge_dir)
                assert state is not None
                dedupe = forwarder._ForwardDedupeState()
        _append_transcript(
            transcript_path,
            {
                "type": "assistant",
                "uuid": "peer-reply",
                "message": {"role": "assistant", "content": "Continuing."},
            },
        )
        after_reply = await _poll_transcript(client, bridge_dir, state, dedupe)

    assert [request["type"] for request in requests] == ["external_conversation_item"] * (
        3 if after_stop else 2
    )
    items = [request["data"] for request in requests]
    if after_stop:
        marker = items.pop(0)
        assert marker["item_data"]["is_meta"] is True
        assert marker["item_data"]["content"] == [
            {"type": "input_text", "text": "[System: Message from another session]"}
        ]
        assert marker["response_id"] == after_reply.current_response_id != "previous"
    else:
        assert after_reply.current_response_id == "previous"
    hidden, reply = items
    assert hidden["item_data"]["is_meta"] is True
    assert hidden["subagent_return_id"] == "agent-1"
    assert reply["item_data"]["content"] == [{"type": "output_text", "text": "Continuing."}]
    assert reply["response_id"] == after_reply.current_response_id


@pytest.mark.asyncio
async def test_failed_settle_checkpoint_leaves_hook_available_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    transcript_state = forwarder.TranscriptForwardState(
        transcript_path=tmp_path / "session.jsonl",
        line_cursor=0,
        current_response_id="resp_ended",
    )
    forwarder._write_forward_state(bridge_dir, transcript_state)
    record_hook_event(bridge_dir, {"hook_event_name": "Stop"})
    posts: list[dict[str, Any]] = []

    def receive(request: httpx.Request) -> httpx.Response:
        posts.append(json.loads(request.content))
        return httpx.Response(202)

    async def unavailable_checkpoint(*_args: object, **_kwargs: object) -> None:
        raise OSError("Synthetic checkpoint write failure")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(receive), base_url="http://test"
    ) as client:
        for fail_write in (True, False):
            with monkeypatch.context() as patch:
                if fail_write:
                    # The persistence boundary fails after the server accepted the edge.
                    patch.setattr(forwarder, "_write_forward_state_async", unavailable_checkpoint)
                pending = forwarder._forward_available_status_events(
                    client=client,
                    session_id="conv_abc",
                    bridge_dir=bridge_dir,
                    state=forwarder.HookForwardState(event_cursor=0, byte_offset=0),
                    retry_tracker=forwarder._PostRetryTracker(),
                    dedupe=forwarder._ForwardDedupeState(),
                    task_subjects={},
                    task_statuses={},
                    task_order=[],
                    response_id="resp_ended",
                )
                if fail_write:
                    with pytest.raises(OSError, match="Synthetic checkpoint write failure"):
                        await pending
                    assert not (bridge_dir / forwarder._HOOK_STATE_FILE).exists()
                else:
                    completed = await pending
                    assert completed.event_cursor == 1

    assert len(posts) == 2
    assert posts[0] == posts[1]
    loaded = forwarder._read_forward_state(bridge_dir)
    assert loaded is not None
    assert loaded.pending_settled_response_id == "resp_ended"
    assert loaded.pending_settled_at is not None


_WAKE_MARKER = "[System: scheduled prompt fired]"
_HOOK_COMMAND = "check-work-is-committed.sh"


def _record(entry_type: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": entry_type,
        "uuid": str(uuid.uuid4()),
        # Claude stamps records when it writes them, at millisecond resolution.
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "isSidechain": False,
        **fields,
    }


def _prompt(text: str) -> dict[str, Any]:
    return _record("user", message={"role": "user", "content": text})


def _reply(text: str) -> dict[str, Any]:
    return _record(
        "assistant",
        requestId=f"req_{uuid.uuid4().hex}",
        message={"role": "assistant", "content": [{"type": "text", "text": text}]},
    )


def _stop_hook_summary(*hook_errors: str) -> dict[str, Any]:
    return _record(
        "system",
        subtype="stop_hook_summary",
        hookCount=2,
        hookErrors=list(hook_errors),
        preventedContinuation=False,
        hasOutput=bool(hook_errors),
        stopReason="",
        level="suggestion",
    )


def _blocked_stop(
    reason: str = "Commit your work before finishing.", **fields: Any
) -> list[dict[str, Any]]:
    """What Claude Code writes when a Stop hook exits 2 with ``reason`` on stderr."""
    return [
        _record(
            "user",
            isMeta=True,
            message={
                "role": "user",
                "content": f"Stop hook feedback:\n[{_HOOK_COMMAND}]: {reason}\n",
            },
            **fields,
        ),
        _stop_hook_summary(f"[{_HOOK_COMMAND}]: {reason}\n"),
    ]


@dataclass
class _FakeOmnigent:
    events: list[dict[str, Any]] = field(default_factory=list)
    unreachable_once_for: set[str] = field(default_factory=set)

    def respond(self, request: httpx.Request) -> httpx.Response:
        event = json.loads(request.content)
        content = event["data"].get("item_data", {}).get("content") or [{}]
        if (text := content[0].get("text")) in self.unreachable_once_for:
            self.unreachable_once_for.discard(text)
            raise httpx.ConnectError("Omnigent is unreachable")
        self.events.append(event)
        return httpx.Response(200, json={"queued": False})

    def items(self) -> list[tuple[str, str, str]]:
        """Posted conversation items as ``(role, text, response_id)``."""
        items = []
        for event in self.events:
            data = event["data"]
            if event["type"] != "external_conversation_item" or data["item_type"] != "message":
                continue
            text = "".join(part["text"] for part in data["item_data"]["content"])
            items.append((data["item_data"]["role"], text, data["response_id"]))
        return items


class _Forwarder:
    """The runner's transcript forwarder for one Claude session, polled by the test."""

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, omnigent: _FakeOmnigent
    ) -> None:
        monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
        monkeypatch.setattr(
            "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
        )
        self._bridge_dir = prepare_bridge_dir("conv", workspace=tmp_path)
        self._transcript = tmp_path / "transcript.jsonl"
        self._transcript.touch()
        self.state = forwarder.TranscriptForwardState(
            transcript_path=self._transcript, line_cursor=0, byte_offset=0
        )
        self.hook_state = forwarder.HookForwardState(event_cursor=0, byte_offset=0)
        self.dedupe = forwarder._ForwardDedupeState()
        self._retry_tracker = forwarder._PostRetryTracker(
            max_permanent_attempts=1, base_delay_s=0.0
        )
        self._hook_retry_tracker = forwarder._PostRetryTracker(
            max_permanent_attempts=1, base_delay_s=0.0
        )
        self._omnigent = omnigent

    def claude_writes(self, *records: dict[str, Any]) -> None:
        with self._transcript.open("a", encoding="utf-8") as transcript:
            for record in records:
                transcript.write(json.dumps(record) + "\n")

    def omnigent_stop_hook_fires(self) -> None:
        """Omnigent's own Stop hook records its edge, as it does beside any other Stop hooks."""
        record_hook_event(self._bridge_dir, {"hook_event_name": "Stop", "session_id": "claude"})

    def restart(self) -> None:
        """A new forwarder process resumes from the durable transcript state."""
        self.dedupe = forwarder._ForwardDedupeState()
        state = forwarder._read_forward_state(self._bridge_dir)
        assert state is not None
        self.state = state

    def restart_from_a_forwarder_without_stop_times(self) -> None:
        """Restart from an older forwarder's state, whose settles have no Stop times."""
        path = self._bridge_dir / forwarder._FORWARDER_STATE_FILE
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw.pop("settled_at") is not None
        raw.pop("stop_hook_feedback_at")
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.restart()

    def poll(self, *, transcript_only: bool = False) -> None:
        """One forwarder poll: the transcript phase, then hooks recorded before it began."""

        async def poll_once() -> None:
            hooks = self._bridge_dir / "hooks.jsonl"
            hooks_cutoff = hooks.stat().st_size if hooks.is_file() else None
            transport = httpx.MockTransport(self._omnigent.respond)
            async with httpx.AsyncClient(
                base_url="http://omnigent", transport=transport
            ) as client:
                self.state = await forwarder._forward_available_items(
                    client=client,
                    session_id="conv",
                    bridge_dir=self._bridge_dir,
                    agent_name="claude",
                    state=self.state,
                    retry_tracker=self._retry_tracker,
                    dedupe=self.dedupe,
                )
                if transcript_only:
                    return
                self.hook_state = await forwarder._forward_available_status_events(
                    client=client,
                    session_id="conv",
                    bridge_dir=self._bridge_dir,
                    state=self.hook_state,
                    retry_tracker=self._hook_retry_tracker,
                    dedupe=self.dedupe,
                    task_subjects={},
                    task_statuses={},
                    task_order=[],
                    response_id=self.state.current_response_id,
                    hooks_cutoff_byte_offset=hooks_cutoff,
                )

        asyncio.run(poll_once())

    def settles(self) -> None:
        """Quiet polls let the forwarder settle the turn its Stop edge ended."""
        self.poll()
        self.poll()
        assert self.dedupe.settled_response_id == self.state.current_response_id

    def turn_ends(self, reply: str) -> None:
        """Claude replies, Omnigent's Stop hook fires, and a quiet poll settles the turn."""
        self.claude_writes(_prompt("Fix the bug."), _reply(reply))
        self.poll()
        self.omnigent_stop_hook_fires()
        self.settles()


@pytest.fixture
def omnigent() -> _FakeOmnigent:
    return _FakeOmnigent()


@pytest.fixture
def stop_forwarder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, omnigent: _FakeOmnigent
) -> _Forwarder:
    return _Forwarder(tmp_path, monkeypatch, omnigent)


@pytest.mark.parametrize("continuation_in_same_poll", [False, True])
def test_a_blocked_stop_continues_the_same_turn(
    stop_forwarder: _Forwarder,
    omnigent: _FakeOmnigent,
    continuation_in_same_poll: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=forwarder.__name__)
    stop_forwarder.turn_ends("Done.")
    settled = stop_forwarder.dedupe.settled_response_id
    stop_forwarder.claude_writes(*_blocked_stop())
    if not continuation_in_same_poll:
        stop_forwarder.poll()
        stop_forwarder.poll()
    stop_forwarder.claude_writes(_reply("Committed."))
    stop_forwarder.poll()
    stop_forwarder.omnigent_stop_hook_fires()
    stop_forwarder.claude_writes(_stop_hook_summary())
    stop_forwarder.settles()

    items = omnigent.items()
    assert [(role, text) for role, text, _ in items] == [
        ("user", "Fix the bug."),
        ("assistant", "Done."),
        ("assistant", "Committed."),
    ]
    assert items[1][2] == items[2][2] == stop_forwarder.dedupe.settled_response_id
    # The cancelled settle is logged, so a false positive can be traced.
    assert any(
        "Stop hook feedback kept the turn open" in r.getMessage()
        and f"active={settled} " in r.getMessage()
        for r in caplog.records
    )


def test_a_fast_blocking_hook_is_seen_before_omnigent_forwards_its_stop(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent
) -> None:
    stop_forwarder.claude_writes(_prompt("Fix the bug."), _reply("Done."))
    stop_forwarder.poll()
    # Both land between polls, so the transcript phase reads the feedback before
    # the hook phase forwards Omnigent's Stop edge.
    stop_forwarder.omnigent_stop_hook_fires()
    stop_forwarder.claude_writes(*_blocked_stop())
    stop_forwarder.poll()
    stop_forwarder.poll()
    stop_forwarder.claude_writes(_reply("Committed."))
    stop_forwarder.poll()
    stop_forwarder.omnigent_stop_hook_fires()
    stop_forwarder.claude_writes(_stop_hook_summary())
    stop_forwarder.settles()

    items = omnigent.items()
    assert [(role, text) for role, text, _ in items] == [
        ("user", "Fix the bug."),
        ("assistant", "Done."),
        ("assistant", "Committed."),
    ]
    assert items[1][2] == items[2][2] == stop_forwarder.dedupe.settled_response_id


def test_a_restart_before_omnigent_forwards_a_blocked_stop_keeps_the_turn(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent
) -> None:
    stop_forwarder.claude_writes(_prompt("Fix the bug."), _reply("Done."))
    stop_forwarder.poll()
    stop_forwarder.omnigent_stop_hook_fires()
    stop_forwarder.claude_writes(*_blocked_stop())
    stop_forwarder.poll(transcript_only=True)
    stop_forwarder.restart()
    stop_forwarder.poll()
    stop_forwarder.poll()
    stop_forwarder.claude_writes(_reply("Committed."))
    stop_forwarder.poll()

    items = omnigent.items()
    assert [text for _, text, _ in items] == ["Fix the bug.", "Done.", "Committed."]
    assert items[1][2] == items[2][2]


def test_a_blocked_stop_survives_a_forwarder_restart(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent
) -> None:
    stop_forwarder.turn_ends("Done.")
    stop_forwarder.claude_writes(*_blocked_stop())
    stop_forwarder.poll()
    stop_forwarder.dedupe = forwarder._ForwardDedupeState()
    stop_forwarder.claude_writes(_reply("Committed."))
    stop_forwarder.poll()

    assert _WAKE_MARKER not in [text for _, text, _ in omnigent.items()]


@pytest.mark.parametrize(
    "between_turns",
    [
        pytest.param([], id="no-stop-hook-output"),
        pytest.param(
            [_stop_hook_summary("Failed with non-blocking status code: lint failed")],
            id="non-blocking-stop-hook-error",
        ),
    ],
)
def test_a_scheduled_wake_after_a_stop_still_opens_a_marked_turn(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent, between_turns: list[dict[str, Any]]
) -> None:
    stop_forwarder.turn_ends("Done.")
    stop_forwarder.claude_writes(*between_turns)
    stop_forwarder.poll()
    stop_forwarder.claude_writes(_reply("The timer fired; checking the build."))
    stop_forwarder.poll()

    items = omnigent.items()
    assert [(role, text) for role, text, _ in items] == [
        ("user", "Fix the bug."),
        ("assistant", "Done."),
        ("user", _WAKE_MARKER),
        ("assistant", "The timer fired; checking the build."),
    ]
    assert items[2][2] == items[3][2] != items[1][2]


def test_a_continuation_retried_after_its_own_stop_stays_in_the_turn(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent
) -> None:
    stop_forwarder.turn_ends("Done.")
    omnigent.unreachable_once_for.add("Committed.")
    stop_forwarder.claude_writes(*_blocked_stop(), _reply("Committed."))
    # The continuation's own Stop is forwarded while its item still waits for a retry.
    stop_forwarder.omnigent_stop_hook_fires()
    stop_forwarder.poll()
    stop_forwarder.poll()

    items = omnigent.items()
    assert [text for _, text, _ in items] == ["Fix the bug.", "Done.", "Committed."]
    assert items[1][2] == items[2][2]


@pytest.mark.parametrize("wake_in_same_poll", [False, True])
def test_replayed_old_stop_hook_feedback_keeps_a_later_turn_settled(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent, wake_in_same_poll: bool
) -> None:
    stop_forwarder.turn_ends("Done.")
    # History copied into a new transcript keeps its original timestamps.
    stop_forwarder.claude_writes(*_blocked_stop(timestamp="2026-01-01T00:00:00.000Z"))
    if not wake_in_same_poll:
        stop_forwarder.poll()
    stop_forwarder.claude_writes(_reply("The timer fired; checking the build."))
    stop_forwarder.poll()

    assert [text for _, text, _ in omnigent.items()] == [
        "Fix the bug.",
        "Done.",
        _WAKE_MARKER,
        "The timer fired; checking the build.",
    ]


def test_replayed_feedback_keeps_a_settle_persisted_without_its_stop_time(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent
) -> None:
    stop_forwarder.turn_ends("Done.")
    stop_forwarder.restart_from_a_forwarder_without_stop_times()
    # Resuming the session replays an earlier blocked Stop from history.
    stop_forwarder.claude_writes(*_blocked_stop(timestamp="2026-01-01T00:00:00.000Z"))
    stop_forwarder.poll()
    stop_forwarder.claude_writes(_reply("The timer fired; checking the build."))
    stop_forwarder.poll()

    items = omnigent.items()
    assert [text for _, text, _ in items] == [
        "Fix the bug.",
        "Done.",
        _WAKE_MARKER,
        "The timer fired; checking the build.",
    ]
    assert items[2][2] == items[3][2] != items[1][2]


def test_a_retried_batch_still_marks_a_wake_before_a_later_blocked_stop(
    stop_forwarder: _Forwarder, omnigent: _FakeOmnigent
) -> None:
    stop_forwarder.turn_ends("Done.")
    omnigent.unreachable_once_for.add(_WAKE_MARKER)
    stop_forwarder.claude_writes(_reply("The timer fired; checking the build."), *_blocked_stop())
    stop_forwarder.poll()
    stop_forwarder.poll()

    items = omnigent.items()
    assert [text for _, text, _ in items] == [
        "Fix the bug.",
        "Done.",
        _WAKE_MARKER,
        "The timer fired; checking the build.",
    ]
    assert items[2][2] == items[3][2] != items[1][2]


@pytest.mark.asyncio
async def test_a_blocked_stop_after_a_batched_backlog_cancels_the_settle(tmp_path: Path) -> None:
    """
    The feedback also cancels the settle when the continuation was posted as an array.

    Production polls pass a batch capability, and the scenarios above do not, so this
    pins the feedback handling that runs after a backlog is flushed as one array.
    """
    bridge_dir = prepare_bridge_dir("conv_batch", workspace=tmp_path)
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "".join(
            json.dumps(record) + "\n" for record in [_prompt("Fix the bug."), _reply("Done.")]
        ),
        encoding="utf-8",
    )
    posted: list[dict[str, Any]] = []
    array_sizes: list[int] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if isinstance(body, list):
            array_sizes.append(len(body))
            posted.extend(event["data"] for event in body)
            return httpx.Response(
                202, json=[{"queued": False, "item_id": f"item-{i}"} for i in range(len(body))]
            )
        posted.append(body["data"])
        return httpx.Response(202, json={"queued": False})

    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path,
        line_cursor=0,
        byte_offset=0,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(transcript_path, 0),
    )
    dedupe = forwarder._ForwardDedupeState()
    tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    capability = forwarder._SessionEventBatchCapability()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handle_request), base_url="http://test"
    ) as client:

        async def _poll(
            current: forwarder.TranscriptForwardState,
        ) -> forwarder.TranscriptForwardState:
            return await forwarder._forward_available_items(
                client=client,
                session_id="conv_batch",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=current,
                retry_tracker=tracker,
                dedupe=dedupe,
                batch_capability=capability,
            )

        state = await _poll(state)
        # The turn's Stop edge settles it, as the forwarder records it.
        dedupe.settled_response_id = state.current_response_id
        dedupe.settled_at = datetime.now(UTC).timestamp()
        with transcript_path.open("a", encoding="utf-8") as transcript:
            for record in [*_blocked_stop(), _reply("Committed."), _reply("Tests pass.")]:
                transcript.write(json.dumps(record) + "\n")
        # A backlog left by a failed post goes up in arrays.
        tracker.draining = True
        state = await _poll(state)

    assert array_sizes == [2]
    assert dedupe.settled_response_id is None
    loaded = forwarder._read_forward_state(bridge_dir)
    assert loaded is not None
    assert loaded.settled_response_id is None
    assert [
        event["item_data"]["content"][0]["text"] for event in posted if event.get("item_data")
    ] == [
        "Fix the bug.",
        "Done.",
        "Committed.",
        "Tests pass.",
    ]
    assert {event["response_id"] for event in posted[1:]} == {state.current_response_id}
