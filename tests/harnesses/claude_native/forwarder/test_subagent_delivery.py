"""Subagent delivery tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    ClaudeTranscriptItem,
    TranscriptReadResult,
    TranscriptRecordItems,
    record_hook_event,
)
from omnigent.native.image_content import CLAUDE_NATIVE_IMAGES_HEADER
from tests.harnesses.claude_native.forwarder._support import (
    _ForwarderClock,
    _get_recorded_request,
    _seed_subagent_on_disk,
    _start_recording_server_with_responses,
    _subagent_drop_row,
)


@pytest.mark.parametrize(("image_count", "mirrored"), [(0, True), (4, True), (4, False)])
async def test_subagent_watcher_forwards_transcript_items_to_child_session(
    tmp_path: Path, image_count: int, mirrored: bool
) -> None:
    """
    After registering a sub-agent, the forwarder tails its
    ``.jsonl`` and POSTs an array of ``external_conversation_item`` events to
    the Omnigent child session id (not the parent's).
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    user_content: Any = "go"
    if image_count:
        image_data = base64.b64encode(b"image" * 300_000).decode("ascii")
        user_content = [
            {"type": "text", "text": "go"},
            *[
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": image_data},
                }
                for _ in range(image_count)
            ],
        ]
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="b6d8fff",
        agent_type="Explore",
        description="Trace data flow",
        tool_use_id="toolu_abc",
        # Real sub-agent transcripts carry ``isSidechain: true`` on
        # every record (that's how Claude marks them as belonging to
        # a child instead of the main thread). The parser's default
        # behavior strips sidechain records, so without this flag
        # the watcher silently posts zero items — pin the real shape
        # here so a regression to that behavior fails this test.
        transcript_records=[
            {
                "isSidechain": True,
                "type": "user",
                "uuid": "sa-user-1",
                "message": {"role": "user", "content": user_content},
            },
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "sa-assistant-1",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "looking now"}],
                },
            },
            *(
                [
                    {
                        "isSidechain": True,
                        "type": "user",
                        "uuid": "sa-user-2",
                        "message": {"role": "user", "content": user_content[1:]},
                    }
                ]
                if image_count
                else []
            ),
        ],
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )

    def response_for(body: object) -> object:
        """Mint a known child id for the start event.

        :param body: Decoded request body.
        :returns: Response payload.
        """
        if isinstance(body, list):
            return [
                {"queued": False, "item_id": f"item-{index}"} for index, _event in enumerate(body)
            ]
        if isinstance(body, dict) and body.get("type") == "external_subagent_start":
            return {"queued": False, "child_session_id": "conv_child_beta"}
        return {}

    info_reads = 0

    def get_response_for(path: str) -> object | None:
        nonlocal info_reads
        if path == "/v1/info":
            info_reads += 1
            return {"features": {"claude_native_images": mirrored}}
        if "/resources/files/" in path:
            return {"id": "stored-image", "name": "image.png"}
        return None

    server, _thread, base_url = _start_recording_server_with_responses(
        response_for, get_response_for=get_response_for
    )
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_parent",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # We need the start event plus one event array addressed to the child.
        child_path = "/v1/sessions/conv_child_beta/events"
        batch: list[dict[str, Any]] | None = None
        for _ in range(40):
            req = await _get_recorded_request(server)
            if req["path"] == child_path and isinstance(req["body"], list):
                batch = req["body"]
                break
        assert batch is not None
        assert all(event["type"] == "external_conversation_item" for event in batch)
        contents = [
            (event["data"]["item_data"].get("role"), event["data"]["item_data"]["content"])
            for event in batch
        ]
        text = [{"type": "input_text", "text": "go"}]
        reply = ("assistant", [{"type": "output_text", "text": "looking now"}])
        stored = [{"type": "input_image", "file_id": "stored-image", "filename": "image.png"}]
        if not image_count:
            assert contents == [("user", text), reply]
        elif mirrored:
            assert contents == [
                ("user", text + stored * image_count),
                reply,
                ("user", stored * image_count),
            ]
        else:
            # Off, the message that held only images isn't mirrored, as before images were read.
            assert contents == [("user", text), reply]
        # One read answers every message with images, on or off.
        assert info_reads == (1 if image_count else 0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()


async def test_subagent_watcher_retries_failed_batch_from_checkpoint(
    tmp_path: Path,
) -> None:
    """
    A rejected child batch leaves its byte cursor behind and retries in order.

    The server deduplicates source ids, so an ambiguous response can safely
    retry the entire batch even if some entries were already applied. The local
    cursor advances only after the acknowledgement arrives.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    subagent_jsonl = _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="retry1",
        agent_type="Explore",
        description="retry item flow",
        tool_use_id="toolu_retry",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "user",
                "uuid": "sa-user-retry",
                "message": {"role": "user", "content": "go"},
            },
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "sa-assistant-retry",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                },
            },
        ],
    )
    state = forwarder.SubagentForwardState(
        subagents={
            "retry1": forwarder.SubagentEntry(
                subagent_id="retry1",
                child_conversation_id="conv_child_retry",
            )
        }
    )
    posted_items: list[str] = []
    batch_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail the first batch and acknowledge its retry.

        :param request: Request issued by the forwarder.
        :returns: Canned Omnigent response.
        """
        nonlocal batch_attempts
        body = json.loads(request.content.decode("utf-8"))
        if not isinstance(body, list):
            return httpx.Response(202, json={})
        batch_attempts += 1
        for event in body:
            row = event["data"]
            item_data = row["item_data"]
            posted_items.append(f"{item_data['role']}:{item_data['content'][0]['text']}")
        if batch_attempts == 1:
            return httpx.Response(503, json={"error": "try again"})
        return httpx.Response(
            202,
            json=[{"queued": False, "item_id": f"item-{index}"} for index, _ in enumerate(body)],
        )

    item_retry_tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://ap",
    ) as client:
        first = await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=state,
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=item_retry_tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )
        second = await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=first,
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=item_retry_tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )

    assert posted_items == ["user:go", "assistant:done", "user:go", "assistant:done"]
    child_state = second.subagents["retry1"]
    assert child_state.byte_offset == subagent_jsonl.stat().st_size
    assert set(child_state.seen_source_ids) == {
        "sa-user-retry:0:message",
        "sa-assistant-retry:0:message",
    }


def test_subagent_batches_obey_count_and_exact_byte_limits() -> None:
    """Batching counts the complete UTF-8 JSON body and truncates one huge item."""
    assert forwarder.MAX_SUBAGENT_EVENT_BATCH_BYTES == 5 * 1024 * 1024

    def pending(index: int, text: str) -> forwarder._PendingSubagentItem:
        return forwarder._PendingSubagentItem(
            item=ClaudeTranscriptItem(
                source_id=f"source-{index}",
                item_type="function_call_output",
                data={"call_id": f"toolu_{index}", "output": text},
                response_id="resp_batch",
            ),
            checkpoint_after=index + 1,
        )

    tiny_batches = forwarder._partition_subagent_batches(
        [pending(index, "ok") for index in range(205)]
    )
    assert [len(batch) for batch in tiny_batches] == [100, 100, 5]

    large_batches = forwarder._partition_subagent_batches(
        [pending(1000, "€" * 1_000_000), pending(1001, "€" * 1_000_000)]
    )
    assert [len(batch) for batch in large_batches] == [1, 1]

    oversized = forwarder._partition_subagent_batches([pending(2000, "€" * 2_000_000)])
    assert len(oversized) == 1
    truncated_output = oversized[0][0].item.data["output"]
    assert isinstance(truncated_output, str)
    assert "content truncated by omnigent" in truncated_output
    for batch in [*tiny_batches, *large_batches, *oversized]:
        assert (
            len(forwarder._encoded_subagent_batch(batch))
            <= forwarder.MAX_SUBAGENT_EVENT_BATCH_BYTES
        )


def test_oversized_subagent_item_does_not_truncate_identifiers() -> None:
    """Batch fitting never rewrites schema-significant identifier fields."""
    name = "n" * forwarder.MAX_SUBAGENT_EVENT_BATCH_BYTES
    entry = forwarder._PendingSubagentItem(
        item=ClaudeTranscriptItem(
            source_id="oversized-name",
            item_type="function_call",
            data={"agent": "claude", "name": name, "arguments": "{}", "call_id": "call-1"},
            response_id="resp-name",
        )
    )

    fitted = forwarder._fit_subagent_item(entry)

    assert fitted.drop_reason is not None
    assert fitted.item.data["name"] == name


@pytest.mark.parametrize(
    ("field_name", "kind"),
    [("input", "input"), ("stdout", "output"), ("stderr", "output")],
)
def test_oversized_subagent_terminal_text_is_truncated(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    kind: str,
) -> None:
    """Large terminal commands and output are shrunk instead of dropped."""
    monkeypatch.setattr(forwarder, "MAX_SUBAGENT_EVENT_BATCH_BYTES", 1024)
    entry = forwarder._PendingSubagentItem(
        item=ClaudeTranscriptItem(
            source_id=f"oversized-terminal-{field_name}",
            item_type="terminal_command",
            data={"kind": kind, field_name: "x" * 2048},
            response_id="resp-terminal",
        )
    )

    fitted = forwarder._fit_subagent_item(entry)

    assert fitted.drop_reason is None
    assert fitted.item.data["kind"] == kind
    terminal_text = fitted.item.data[field_name]
    assert isinstance(terminal_text, str)
    assert "content truncated by omnigent" in terminal_text
    assert len(forwarder._encoded_subagent_batch([fitted])) <= 1024


def test_subagent_batch_partitioning_encodes_items_linearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Byte accounting never re-encodes the growing batch prefix."""

    entries = [
        forwarder._PendingSubagentItem(
            item=ClaudeTranscriptItem(
                source_id=f"linear-{index}",
                item_type="message",
                data={"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                response_id="resp_linear",
            )
        )
        for index in range(20)
    ]
    encoded_item_count = 0
    original_encode = forwarder._encoded_subagent_batch

    def record_encode(items: list[forwarder._PendingSubagentItem]) -> bytes:
        nonlocal encoded_item_count
        encoded_item_count += len(items)
        return original_encode(items)

    monkeypatch.setattr(forwarder, "_encoded_subagent_batch", record_encode)

    batches = forwarder._partition_subagent_batches(entries)

    assert batches == [entries]
    assert encoded_item_count == 2 * len(entries)


@pytest.mark.asyncio
async def test_subagent_batch_partitioning_runs_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Child-history JSON sizing does not block the live forwarding loop."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-worker.jsonl").write_text("", encoding="utf-8")
    entry = forwarder.SubagentEntry(
        subagent_id="worker",
        child_conversation_id="conv_child_worker",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"worker": entry}),
    )
    event_loop_thread = threading.current_thread()
    partition_threads: list[threading.Thread] = []
    original_partition = forwarder._partition_subagent_batches

    def record_partition(
        items: list[forwarder._PendingSubagentItem],
    ) -> list[list[forwarder._PendingSubagentItem]]:
        partition_threads.append(threading.current_thread())
        return original_partition(items)

    def reject_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request: {request.url}")

    monkeypatch.setattr(forwarder, "_partition_subagent_batches", record_partition)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(reject_request),
        base_url="http://ap",
    ) as client:
        await forwarder._forward_one_subagent(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            subagents_dir=subagents_dir,
            entry=entry,
            agent_name="claude-native-ui",
            checkpoint=checkpoint,
            item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            batch_capability=forwarder._SessionEventBatchCapability(),
            status_capability=forwarder._SubagentStatusCapability(),
        )

    assert partition_threads
    assert all(thread is not event_loop_thread for thread in partition_threads)


@pytest.mark.asyncio
async def test_untruncatable_subagent_item_is_dead_lettered_and_checkpointed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One impossible item cannot livelock every later child-history poll."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-oversized.jsonl").write_text("{}\n", encoding="utf-8")
    item = ClaudeTranscriptItem(
        source_id="oversized-untruncatable",
        item_type="message",
        data={"x" * forwarder.MAX_SUBAGENT_EVENT_BATCH_BYTES: 1},
        response_id="resp_oversized",
    )
    read_result = TranscriptReadResult(
        line_cursor=1,
        byte_offset=3,
        current_response_id=None,
        items=[item],
        record_items=(TranscriptRecordItems(next_byte_offset=3, items=(item,)),),
    )
    monkeypatch.setattr(
        forwarder,
        "read_transcript_items_from_offset",
        lambda *args, **kwargs: read_result,
    )
    entry = forwarder.SubagentEntry(
        subagent_id="oversized",
        child_conversation_id="conv_child_oversized",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"oversized": entry}),
    )

    def reject_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request: {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(reject_request),
        base_url="http://ap",
    ) as client:
        await forwarder._forward_one_subagent(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            subagents_dir=subagents_dir,
            entry=entry,
            agent_name="claude-native-ui",
            checkpoint=checkpoint,
            item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            batch_capability=forwarder._SessionEventBatchCapability(),
            status_capability=forwarder._SubagentStatusCapability(),
        )

    updated = checkpoint.state.subagents["oversized"]
    assert updated.byte_offset == 3
    assert updated.seen_source_ids == (item.source_id,)
    dead_letter = json.loads(
        (bridge_dir / "dead_letter.jsonl").read_text(encoding="utf-8").strip()
    )
    assert dead_letter["payload"]["source_id"] == item.source_id
    assert "no truncatable text" in dead_letter["reason"]
    assert dead_letter["http_status"] == 413

    row = _subagent_drop_row(caplog)
    assert row["session_id"] == "conv_child_oversized"
    assert row["attributes"]["parent_session_id"] == "conv_parent"
    assert row["attributes"]["drop_reason"] == "oversized_item"
    assert row["attributes"]["item_count"] == "1"
    assert row["attributes"]["http_status"] == "413"
    assert row["attributes"]["response_id"] == "resp_oversized"
    assert "exception_type" not in row["attributes"]
    assert "x" * 100 not in json.dumps(row["attributes"])


@pytest.mark.asyncio
async def test_subagent_images_that_keep_failing_leave_their_text(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    image = {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(b"image").decode(),
        },
    }
    records = [
        {
            "isSidechain": True,
            "type": "user",
            "uuid": "with-text",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "[Image #1] go"}, image],
            },
        },
        {
            "isSidechain": True,
            "type": "user",
            "uuid": "image-only",
            "message": {"role": "user", "content": [image]},
        },
    ]
    transcript = "".join(json.dumps(record) + "\n" for record in records)
    (subagents_dir / "agent-worker.jsonl").write_text(transcript, encoding="utf-8")
    # Long quiet, so only a message still waiting keeps the child from being reported idle.
    entry = forwarder.SubagentEntry(
        subagent_id="worker", child_conversation_id="conv_child_worker", last_activity_ts=0.0
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir, forwarder.SubagentForwardState(subagents={"worker": entry})
    )
    uploads = 0
    batches: list[list[dict[str, Any]]] = []
    statuses: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"features": {"claude_native_images": True}})
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path.endswith("/resources/files"):
            uploads += 1
            return httpx.Response(403)
        body = json.loads(request.content)
        if not isinstance(body, list):
            statuses.append(body)
            return httpx.Response(202, json={})
        batches.append(body)
        return httpx.Response(
            200,
            json=[
                {"queued": False, "item_id": f"item-{index}"} for index, _event in enumerate(body)
            ],
            headers={CLAUDE_NATIVE_IMAGES_HEADER: "1"},
        )

    tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://ap"
    ) as client:
        # Three refusals per message, one message at a time, and a pass that reads the end.
        for _ in range(6):
            await forwarder._forward_one_subagent(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                subagents_dir=subagents_dir,
                entry=checkpoint.state.subagents["worker"],
                agent_name="claude-native-ui",
                checkpoint=checkpoint,
                item_retry_tracker=tracker,
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                batch_capability=forwarder._SessionEventBatchCapability(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

    assert uploads == 6
    assert [[event["data"]["item_data"]["content"] for event in batch] for batch in batches] == [
        [[{"type": "input_text", "text": "[Image #1] go"}]],
        [[{"type": "input_text", "text": "[Image #1]"}]],
    ]
    assert checkpoint.state.subagents["worker"].byte_offset == len(transcript.encode("utf-8"))
    assert not (bridge_dir / "dead_letter.jsonl").exists()
    assert statuses == [{"type": "external_session_status", "data": {"status": "running"}}]


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [(b"first",), (b"first", b"second")], ids=["one", "every"])
@pytest.mark.parametrize("arrays", [True, False], ids=["batch", "one-by-one"])
async def test_a_subagent_message_with_a_refused_image_keeps_its_image_count(
    tmp_path: Path, arrays: bool, refused: tuple[bytes, ...]
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    images = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(image).decode(),
            },
        }
        for image in (b"first", b"second")
    ]
    text = {"type": "text", "text": "[Image #1] [Image #2] describe"}
    record = {
        "isSidechain": True,
        "type": "user",
        "uuid": "two-images",
        "message": {"role": "user", "content": [text, *images]},
    }
    (subagents_dir / "agent-worker.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    entry = forwarder.SubagentEntry(
        subagent_id="worker", child_conversation_id="conv_child_worker"
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir, forwarder.SubagentForwardState(subagents={"worker": entry})
    )
    events: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return httpx.Response(200, json={"features": {"claude_native_images": True}})
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path.endswith("/resources/files"):
            if any(image in request.read() for image in refused):
                return httpx.Response(415)
            return httpx.Response(201, json={"id": "second-upload", "name": "image.png"})
        body = json.loads(request.content)
        if isinstance(body, list):
            events.extend(body)
            return httpx.Response(
                200,
                json=[
                    {"queued": False, "item_id": f"item-{index}"}
                    for index, _event in enumerate(body)
                ],
            )
        if body.get("type") == "external_conversation_item":
            events.append(body)
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://ap"
    ) as client:
        await forwarder._forward_one_subagent(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            subagents_dir=subagents_dir,
            entry=entry,
            agent_name="claude-native-ui",
            checkpoint=checkpoint,
            item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            # A server that predates event arrays gets each item on its own.
            batch_capability=forwarder._SessionEventBatchCapability(
                supported=None if arrays else False
            ),
            status_capability=forwarder._SubagentStatusCapability(),
        )

    # The server matches the echo to its queued message by both images, not the ones stored.
    assert [event["data"].get("native_image_count") for event in events] == [2]
    assert events[0]["data"]["item_data"]["content"] == (
        [{"type": "input_text", "text": text["text"]}]
        if len(refused) == 2
        else [
            {"type": "input_text", "text": "describe"},
            {"type": "input_image", "file_id": "second-upload", "filename": "image.png"},
        ]
    )


@pytest.mark.asyncio
async def test_subagent_batches_fall_back_once_for_older_server(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A server that rejects event arrays receives individual events thereafter."""

    def pending(index: int) -> forwarder._PendingSubagentItem:
        return forwarder._PendingSubagentItem(
            item=ClaudeTranscriptItem(
                source_id=f"fallback-{index}",
                item_type="message",
                data={
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": str(index)}],
                },
                response_id="resp_fallback",
            )
        )

    bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        bodies.append(body)
        if isinstance(body, list):
            return httpx.Response(
                422,
                json={
                    "detail": [
                        {
                            "type": "model_attributes_type",
                            "loc": ["body"],
                            "msg": "Input should be a valid dictionary",
                        }
                    ]
                },
            )
        return httpx.Response(202, json={"queued": False, "item_id": "item_fallback"})

    capability = forwarder._SessionEventBatchCapability()
    caplog.set_level(logging.INFO)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://ap",
    ) as client:
        await forwarder._post_external_conversation_items(
            client,
            session_id="conv_child_one",
            items=[pending(1), pending(2)],
            batch_capability=capability,
        )
        await forwarder._post_external_conversation_items(
            client,
            session_id="conv_child_two",
            items=[pending(3), pending(4)],
            batch_capability=capability,
        )

    assert capability.supported is False
    assert len([body for body in bodies if isinstance(body, list)]) == 1
    individual_source_ids = {
        body["data"]["source_id"] for body in bodies if isinstance(body, dict)
    }
    assert individual_source_ids == {"fallback-1", "fallback-2", "fallback-3", "fallback-4"}
    assert "does not accept session event arrays" in caplog.text


@pytest.mark.asyncio
async def test_subagent_batch_failure_resumes_at_first_unsent_record(tmp_path: Path) -> None:
    """A failed second batch keeps the durable cursor after record 100."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    records = [
        {
            "isSidechain": True,
            "type": "assistant",
            "uuid": f"sa-{index}",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": f"item {index}"}],
            },
        }
        for index in range(150)
    ]
    subagent_jsonl = _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="checkpoint",
        agent_type="Explore",
        description="large history",
        tool_use_id="toolu_checkpoint",
        transcript_records=records,
    )
    state = forwarder.SubagentForwardState(
        subagents={
            "checkpoint": forwarder.SubagentEntry(
                subagent_id="checkpoint",
                child_conversation_id="conv_child_checkpoint",
            )
        }
    )
    attempts: list[list[str]] = []
    failed_second_batch = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal failed_second_batch
        body = json.loads(request.content.decode("utf-8"))
        if not isinstance(body, list):
            return httpx.Response(202, json={})
        source_ids = [event["data"]["source_id"] for event in body]
        attempts.append(source_ids)
        if source_ids[0].startswith("sa-100:") and not failed_second_batch:
            failed_second_batch = True
            return httpx.Response(503, json={"error": "retry"})
        return httpx.Response(
            202,
            json=[{"queued": False, "item_id": f"item-{index}"} for index, _ in enumerate(body)],
        )

    tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        first = await forwarder._forward_available_subagents(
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
        with subagent_jsonl.open("rb") as handle:
            expected_offset = sum(len(handle.readline()) for _ in range(100))
        assert first.subagents["checkpoint"].byte_offset == expected_offset
        persisted = forwarder._read_subagent_forward_state(bridge_dir)
        assert persisted.subagents["checkpoint"].byte_offset == expected_offset

        second = await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=first,
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )

    assert second.subagents["checkpoint"].byte_offset == subagent_jsonl.stat().st_size
    attempted_ids = [source_id for batch in attempts for source_id in batch]
    assert all(attempted_ids.count(f"sa-{index}:0:message") == 1 for index in range(100))
    assert all(attempted_ids.count(f"sa-{index}:0:message") == 2 for index in range(100, 150))


def _subagent_assistant_record(uuid: str, model: str) -> dict[str, Any]:
    """Return one sub-agent assistant transcript record answered by ``model``."""
    return {
        "isSidechain": True,
        "type": "assistant",
        "uuid": uuid,
        "message": {
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": uuid}],
        },
    }


async def test_subagent_reports_its_own_model_to_its_child_session(tmp_path: Path) -> None:
    """
    A sub-agent reports the model in its own transcript on the child session.

    A forwarder restarted after a failed post retries the checkpointed model
    without re-reading it; once posted, a restart that re-reads the whole
    transcript does not post again, and a later model change posts once. The
    parent session never receives the child's model.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    subagent_jsonl = _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="modelchild",
        agent_type="Explore",
        description="cheap search",
        tool_use_id="toolu_model",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "user",
                "uuid": "sa-user",
                "message": {"role": "user", "content": "go"},
            },
            _subagent_assistant_record("sa-haiku", "claude-haiku-4-5"),
        ],
    )
    state = forwarder.SubagentForwardState(
        subagents={
            "modelchild": forwarder.SubagentEntry(
                subagent_id="modelchild",
                child_conversation_id="conv_child_model",
            )
        }
    )
    model_posts: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if isinstance(body, list):
            return httpx.Response(
                202,
                json=[
                    {"queued": False, "item_id": f"item-{index}"} for index, _ in enumerate(body)
                ],
            )
        if body.get("type") == "external_model_change":
            model_posts.append((request.url.path, body["data"]["model"]))
            if len(model_posts) == 1:
                return httpx.Response(503, json={"error": "retry"})
        return httpx.Response(202, json={})

    status_tracker = forwarder._PostRetryTracker(base_delay_s=0.0)

    async def poll(
        client: httpx.AsyncClient, current: forwarder.SubagentForwardState
    ) -> forwarder.SubagentForwardState:
        return await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=current,
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            status_retry_tracker=status_tracker,
        )

    child_path = "/v1/sessions/conv_child_model/events"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        await poll(client, state)
        assert model_posts == [(child_path, "claude-haiku-4-5")]

        # The checkpoint keeps the unposted model past the transcript cursor,
        # so a restarted forwarder retries it without reading the record again.
        reloaded = forwarder._read_subagent_forward_state(bridge_dir).subagents["modelchild"]
        assert reloaded.byte_offset == subagent_jsonl.stat().st_size
        assert (reloaded.observed_model, reloaded.posted_model) == ("claude-haiku-4-5", None)
        state = await poll(
            client, forwarder.SubagentForwardState(subagents={"modelchild": reloaded})
        )
        assert model_posts[-1] == (child_path, "claude-haiku-4-5")
        assert len(model_posts) == 2

        # A restarted forwarder that re-reads the whole transcript does not re-post.
        restarted = forwarder._read_subagent_forward_state(bridge_dir)
        assert restarted.subagents["modelchild"].posted_model == "claude-haiku-4-5"
        rewound = replace(restarted.subagents["modelchild"], byte_offset=0)
        state = await poll(
            client, forwarder.SubagentForwardState(subagents={"modelchild": rewound})
        )
        assert len(model_posts) == 2

        with subagent_jsonl.open("a", encoding="utf-8") as handle:
            record = _subagent_assistant_record("sa-sonnet", "claude-sonnet-4-5")
            handle.write(json.dumps(record) + "\n")
        state = await poll(client, state)

    assert model_posts == [
        (child_path, "claude-haiku-4-5"),
        (child_path, "claude-haiku-4-5"),
        (child_path, "claude-sonnet-4-5"),
    ]
    assert state.subagents["modelchild"].posted_model == "claude-sonnet-4-5"


@pytest.mark.asyncio
async def test_permanent_batch_failure_redrives_items_individually(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poison event cannot discard valid siblings from a failed batch."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-redrive.jsonl").write_text("{}\n", encoding="utf-8")
    items = tuple(
        ClaudeTranscriptItem(
            source_id=source_id,
            item_type="message",
            data={"role": "assistant", "content": [{"type": "text", "text": source_id}]},
            response_id="resp_redrive",
        )
        for source_id in ("before-poison", "poison", "after-poison")
    )
    read_result = TranscriptReadResult(
        line_cursor=3,
        byte_offset=30,
        current_response_id=None,
        items=list(items),
        record_items=tuple(
            TranscriptRecordItems(next_byte_offset=(index + 1) * 10, items=(item,))
            for index, item in enumerate(items)
        ),
    )
    monkeypatch.setattr(
        forwarder,
        "read_transcript_items_from_offset",
        lambda *args, **kwargs: read_result,
    )
    entry = forwarder.SubagentEntry(
        subagent_id="redrive",
        child_conversation_id="conv_child_redrive",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"redrive": entry}),
    )
    request_bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        request_bodies.append(body)
        if isinstance(body, list):
            return httpx.Response(400, json={"error": "poison in batch"})
        if body["type"] == "external_conversation_item":
            if body["data"]["source_id"] == "poison":
                return httpx.Response(400, json={"error": "poison"})
            return httpx.Response(202, json={"queued": False, "item_id": "item-ok"})
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://ap",
    ) as client:
        await forwarder._forward_one_subagent(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            subagents_dir=subagents_dir,
            entry=entry,
            agent_name="claude-native-ui",
            checkpoint=checkpoint,
            item_retry_tracker=forwarder._PostRetryTracker(
                base_delay_s=0.0,
                max_permanent_attempts=1,
            ),
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            batch_capability=forwarder._SessionEventBatchCapability(),
            status_capability=forwarder._SubagentStatusCapability(),
        )

    individual_source_ids = [
        body["data"]["source_id"]
        for body in request_bodies
        if isinstance(body, dict) and body.get("type") == "external_conversation_item"
    ]
    assert individual_source_ids == ["before-poison", "poison", "after-poison"]
    updated = checkpoint.state.subagents["redrive"]
    assert updated.byte_offset == 30
    assert updated.seen_source_ids == tuple(item.source_id for item in items)
    dead_letters = [
        json.loads(line)
        for line in (bridge_dir / "dead_letter.jsonl").read_text("utf-8").splitlines()
    ]
    assert [record["payload"]["source_id"] for record in dead_letters] == ["poison"]


@pytest.mark.asyncio
async def test_individual_redrive_honors_not_confirmed_retry_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fallback item is retried before a not-confirmed 503 is dead-lettered."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-retry.jsonl").write_text("{}\n", encoding="utf-8")
    item = ClaudeTranscriptItem(
        source_id="retry-not-confirmed",
        item_type="message",
        data={"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
        response_id="resp-retry",
    )
    read_result = TranscriptReadResult(
        line_cursor=1,
        byte_offset=10,
        current_response_id=None,
        items=[item],
        record_items=(TranscriptRecordItems(next_byte_offset=10, items=(item,)),),
    )
    monkeypatch.setattr(
        forwarder,
        "read_transcript_items_from_offset",
        lambda *args, **kwargs: read_result,
    )
    entry = forwarder.SubagentEntry(
        subagent_id="retry",
        child_conversation_id="conv_child_retry",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"retry": entry}),
    )
    batch_attempts = 0
    individual_attempts = 0
    forward_successes = 0

    def note_forward_success() -> None:
        nonlocal forward_successes
        forward_successes += 1

    monkeypatch.setattr(forwarder, "_note_forward_success", note_forward_success)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal batch_attempts, individual_attempts
        body = json.loads(request.content.decode("utf-8"))
        if isinstance(body, list):
            batch_attempts += 1
        else:
            individual_attempts += 1
        return httpx.Response(
            503,
            json={"error": "subagent_delivery_not_confirmed"},
        )

    retry_tracker = forwarder._PostRetryTracker(
        base_delay_s=0.0,
        max_permanent_attempts=1,
        max_not_confirmed_attempts=2,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(3):
            await forwarder._forward_one_subagent(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                subagents_dir=subagents_dir,
                entry=checkpoint.state.subagents["retry"],
                agent_name="claude-native-ui",
                checkpoint=checkpoint,
                item_retry_tracker=retry_tracker,
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                batch_capability=forwarder._SessionEventBatchCapability(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

    assert batch_attempts == 2
    assert individual_attempts == 2
    assert forward_successes == 0
    assert checkpoint.state.subagents["retry"].byte_offset == 10
    dead_letters = [
        json.loads(line)
        for line in (bridge_dir / "dead_letter.jsonl").read_text("utf-8").splitlines()
    ]
    assert [record["payload"]["source_id"] for record in dead_letters] == [item.source_id]
    assert dead_letters[0]["reason"] == "delivery not confirmed after retries"

    row = _subagent_drop_row(caplog)
    assert row["session_id"] == "conv_child_retry"
    assert row["attributes"]["drop_reason"] == "delivery_not_confirmed"
    assert row["attributes"]["http_status"] == "503"
    assert row["attributes"]["attempts"] == "2"
    assert row["attributes"]["exception_type"] == "HTTPStatusError"


@pytest.mark.asyncio
async def test_undeliverable_subagent_status_stops_after_not_confirmed_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child status the runner cannot hand to its parent is not resent forever."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-orphan.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        forwarder,
        "read_transcript_items_from_offset",
        lambda *args, **kwargs: TranscriptReadResult(
            line_cursor=0, byte_offset=0, current_response_id=None, items=[]
        ),
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(
            subagents={
                "orphan": forwarder.SubagentEntry(
                    subagent_id="orphan",
                    child_conversation_id="conv_child_orphan",
                    last_activity_ts=time.time() - forwarder._SUBAGENT_IDLE_THRESHOLD_S - 1,
                    last_status="running",
                    delivery_error=forwarder._SUBAGENT_DROPPED_ITEM_REASON,
                )
            }
        ),
    )
    posted_statuses: list[str] = []
    relayed_message = (
        "Runner rejected external_session_status 'failed' with status 503: "
        '{"error":"subagent_delivery_not_confirmed","reason":"missing_parent_inbox"}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        posted_statuses.append(json.loads(request.content)["data"]["status"])
        return httpx.Response(
            503, json={"error": {"code": "runner_unavailable", "message": relayed_message}}
        )

    status_retry_tracker = forwarder._PostRetryTracker(
        base_delay_s=0.0, max_not_confirmed_attempts=2
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(4):
            await forwarder._forward_one_subagent(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                subagents_dir=subagents_dir,
                entry=checkpoint.state.subagents["orphan"],
                agent_name="claude-native-ui",
                checkpoint=checkpoint,
                item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                status_retry_tracker=status_retry_tracker,
                batch_capability=forwarder._SessionEventBatchCapability(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

    assert posted_statuses == ["failed", "failed"]
    assert checkpoint.state.subagents["orphan"].last_status == "failed"


@pytest.mark.asyncio
async def test_subagent_batch_backoff_survives_new_tail_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Appending later items cannot reset backoff for the failing head item."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-backoff.jsonl").write_text("{}\n", encoding="utf-8")

    def transcript_item(source_id: str) -> ClaudeTranscriptItem:
        return ClaudeTranscriptItem(
            source_id=source_id,
            item_type="message",
            data={"role": "assistant", "content": [{"type": "text", "text": source_id}]},
            response_id="resp-backoff",
        )

    first = transcript_item("first")
    second = transcript_item("second")
    current_result = TranscriptReadResult(
        line_cursor=1,
        byte_offset=10,
        current_response_id=None,
        items=[first],
        record_items=(TranscriptRecordItems(next_byte_offset=10, items=(first,)),),
    )
    read_calls = 0

    def read_items(*args: object, **kwargs: object) -> TranscriptReadResult:
        nonlocal read_calls
        read_calls += 1
        return current_result

    monkeypatch.setattr(forwarder, "read_transcript_items_from_offset", read_items)
    entry = forwarder.SubagentEntry(
        subagent_id="backoff",
        child_conversation_id="conv_child_backoff",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"backoff": entry}),
    )
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(502, text="unavailable")

    retry_tracker = forwarder._PostRetryTracker(base_delay_s=60.0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        await forwarder._forward_one_subagent(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            subagents_dir=subagents_dir,
            entry=entry,
            agent_name="claude-native-ui",
            checkpoint=checkpoint,
            item_retry_tracker=retry_tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            batch_capability=forwarder._SessionEventBatchCapability(),
            status_capability=forwarder._SubagentStatusCapability(),
        )
        current_result = TranscriptReadResult(
            line_cursor=2,
            byte_offset=20,
            current_response_id=None,
            items=[first, second],
            record_items=(
                TranscriptRecordItems(next_byte_offset=10, items=(first,)),
                TranscriptRecordItems(next_byte_offset=20, items=(second,)),
            ),
        )
        await forwarder._forward_one_subagent(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            subagents_dir=subagents_dir,
            entry=entry,
            agent_name="claude-native-ui",
            checkpoint=checkpoint,
            item_retry_tracker=retry_tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            batch_capability=forwarder._SessionEventBatchCapability(),
            status_capability=forwarder._SubagentStatusCapability(),
        )

    assert requests == 1
    assert read_calls == 1


@pytest.mark.asyncio
async def test_subagent_cleanup_swallows_finished_worker_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rotation cleanup cannot re-raise an already-finished worker error."""

    async def fail() -> forwarder.SubagentForwardState:
        raise RuntimeError("worker failed")

    task = asyncio.create_task(fail())
    await asyncio.sleep(0)

    await forwarder._cancel_subagent_forward_task(task)

    assert "worker failed during cleanup" in caplog.text


@pytest.mark.asyncio
async def test_subagent_history_drains_eight_children_concurrently(tmp_path: Path) -> None:
    """Independent child conversations are concurrent while each stays ordered."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    entries: dict[str, forwarder.SubagentEntry] = {}
    for index in range(16):
        subagent_id = f"parallel-{index}"
        _seed_subagent_on_disk(
            transcript_path=transcript_path,
            subagent_id=subagent_id,
            agent_type="Explore",
            description="parallel backlog",
            tool_use_id=f"toolu_parallel_{index}",
            transcript_records=[
                {
                    "isSidechain": True,
                    "type": "assistant",
                    "uuid": f"parallel-message-{index}",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": str(index)}],
                    },
                }
            ],
        )
        entries[subagent_id] = forwarder.SubagentEntry(
            subagent_id=subagent_id,
            child_conversation_id=f"conv_child_{index}",
        )

    active = 0
    maximum_active = 0
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, maximum_active
        body = json.loads(request.content.decode("utf-8"))
        if not isinstance(body, list):
            return httpx.Response(202, json={})
        active += 1
        maximum_active = max(maximum_active, active)
        if active == 8:
            release.set()
        try:
            await release.wait()
        finally:
            active -= 1
        return httpx.Response(
            202,
            json=[{"queued": False, "item_id": f"item-{index}"} for index, _ in enumerate(body)],
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        await asyncio.wait_for(
            forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                state=forwarder.SubagentForwardState(subagents=entries),
                agent_name="claude-native-ui",
                start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            ),
            timeout=3.0,
        )
    assert maximum_active == 8


@pytest.mark.asyncio
async def test_concurrent_subagent_502s_recover_without_phantom_completion(
    tmp_path: Path,
) -> None:
    """A failed fan-out retries every child before any child can finish idle."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    old_activity = time.time() - forwarder._SUBAGENT_IDLE_THRESHOLD_S - 60
    entries: dict[str, forwarder.SubagentEntry] = {}
    for index in range(5):
        subagent_id = f"recover-{index}"
        _seed_subagent_on_disk(
            transcript_path=transcript_path,
            subagent_id=subagent_id,
            agent_type="Explore",
            description="concurrent retry",
            tool_use_id=f"toolu_recover_{index}",
            transcript_records=[
                {
                    "isSidechain": True,
                    "type": "assistant",
                    "uuid": f"recover-message-{index}",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": str(index)}],
                    },
                }
            ],
        )
        entries[subagent_id] = forwarder.SubagentEntry(
            subagent_id=subagent_id,
            child_conversation_id=f"conv_recover_{index}",
            last_activity_ts=old_activity,
            last_status="running",
        )

    attempts: dict[str, int] = {}
    statuses: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        child_id = request.url.path.split("/")[-2]
        if isinstance(body, list):
            attempts[child_id] = attempts.get(child_id, 0) + 1
            if attempts[child_id] == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(202, json=[{"item_id": f"item-{child_id}"}])
        if body.get("type") in {"external_session_status", "subagent.status"}:
            statuses.append((child_id, body))
        return httpx.Response(202, json={})

    tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    state = forwarder.SubagentForwardState(subagents=entries)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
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
        assert statuses == []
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
        quiet_entries = {
            subagent_id: replace(entry, last_activity_ts=old_activity)
            for subagent_id, entry in state.subagents.items()
        }
        state = await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=forwarder.SubagentForwardState(subagents=quiet_entries),
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=tracker,
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )

    assert set(attempts.values()) == {2}
    assert sorted(child_id for child_id, _ in statuses) == [f"conv_recover_{i}" for i in range(5)]
    assert [body for _, body in statuses] == [
        {"type": "subagent.status", "data": {"idle": True}}
    ] * 5
    assert all(entry.delivery_error is None for entry in state.subagents.values())


@pytest.mark.asyncio
async def test_subagent_item_drop_writes_dead_letter(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A permanently-rejected sub-agent transcript item is dead-lettered (#1120).

    Drives the real ``_forward_available_subagents`` drop path: the
    ``external_subagent_start`` POST succeeds, the child item POST is rejected
    with a permanent 400 (and the item tracker exhausts on the first failure),
    so the dropped item is appended to ``{bridge_dir}/dead_letter.jsonl`` instead
    of being silently lost.

    :param tmp_path: Pytest temp dir for the bridge dir and transcript.
    """
    forwarder._reset_forward_health()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="dl1",
        agent_type="Explore",
        description="dead-letter item flow",
        tool_use_id="toolu_dl",
        transcript_records=[
            {
                "isSidechain": True,
                "type": "assistant",
                "uuid": "sa-assistant-dl",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "lost"}],
                },
            },
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Accept the start POST; permanently reject the child item POST.

        :param request: Request issued by the forwarder.
        :returns: Canned Omnigent response.
        """
        body = json.loads(request.content.decode("utf-8"))
        if isinstance(body, dict) and body.get("type") == "external_subagent_start":
            return httpx.Response(200, json={"child_session_id": "conv_child_dl"})
        if isinstance(body, list) or body.get("type") == "external_conversation_item":
            return httpx.Response(400, json={"error": "nope"})
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://ap",
    ) as client:
        await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=forwarder.SubagentForwardState(subagents={}),
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            item_retry_tracker=forwarder._PostRetryTracker(
                base_delay_s=0.0, max_permanent_attempts=1
            ),
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )

    forwarder._reset_forward_health()
    dl_path = bridge_dir / "dead_letter.jsonl"
    lines = dl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["session_id"] == "conv_child_dl"
    assert record["event_type"] == "external_conversation_item"
    assert record["payload"]["item_data"]["content"][0]["text"] == "lost"

    row = _subagent_drop_row(caplog)
    assert row["session_id"] == "conv_child_dl"
    assert row["attributes"]["parent_session_id"] == "conv_parent"
    assert row["attributes"]["drop_reason"] == "permanent_http_failure"
    assert row["attributes"]["http_status"] == "400"
    assert row["attributes"]["attempts"] == "1"
    assert row["attributes"]["exception_type"] == "HTTPStatusError"
    assert "lost" not in json.dumps(row["attributes"])


@pytest.mark.asyncio
async def test_subagent_start_drop_writes_dead_letter(tmp_path: Path) -> None:
    """
    A permanently-rejected sub-agent START is dead-lettered (#1120).

    :param tmp_path: Pytest temp dir for the bridge dir and transcript.
    """
    forwarder._reset_forward_health()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="dlstart1",
        agent_type="Explore",
        description="dead-letter start flow",
        tool_use_id="toolu_dlstart",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Permanently reject the sub-agent start POST.

        :param request: Request issued by the forwarder.
        :returns: Canned Omnigent response.
        """
        return httpx.Response(400, json={"error": "nope"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://ap",
    ) as client:
        await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conv_parent",
            bridge_dir=bridge_dir,
            transcript_path=transcript_path,
            state=forwarder.SubagentForwardState(subagents={}),
            agent_name="claude-native-ui",
            start_retry_tracker=forwarder._PostRetryTracker(
                base_delay_s=0.0, max_permanent_attempts=1
            ),
            item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
        )

    forwarder._reset_forward_health()
    dl_path = bridge_dir / "dead_letter.jsonl"
    lines = dl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["session_id"] == "conv_parent"
    assert record["event_type"] == "external_subagent_start"
    assert record["payload"]["subagent_id"] == "dlstart1"
    assert record["payload"]["agent_type"] == "Explore"


@pytest.mark.asyncio
async def test_a_start_given_up_after_its_budget_is_tried_again_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start given up after its retry budget stays parked for the rest of the run, even
    as the state is re-read from disk, and the next run registers it. A rejected start
    stays parked for good."""
    clock = _ForwarderClock()
    monkeypatch.setattr(forwarder, "time", clock)
    forwarder._reset_forward_health()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    parent_transcript = None
    for subagent_id in ("budget1", "reject1"):
        seeded = _seed_subagent_on_disk(
            transcript_path=transcript_path,
            subagent_id=subagent_id,
            agent_type="Explore",
            description=f"{subagent_id} start flow",
            tool_use_id=f"toolu_{subagent_id}",
        )
        parent_transcript = parent_transcript or seeded
    # budget1 spawns a child of its own, which can only attach once budget1 registers.
    _seed_subagent_on_disk(
        transcript_path=transcript_path,
        subagent_id="child1",
        agent_type="Explore",
        description="child1 start flow",
        tool_use_id="toolu_child1",
        spawn_transcript_path=parent_transcript,
    )
    starts: list[str] = []
    healthy = False

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if not isinstance(body, dict) or body.get("type") != "external_subagent_start":
            return httpx.Response(202, json={})
        subagent_id = body["data"]["subagent_id"]
        starts.append(subagent_id)
        if subagent_id == "reject1":
            return httpx.Response(400, json={"error": "nope"})
        if healthy:
            return httpx.Response(200, json={"child_session_id": f"conv_child_{subagent_id}"})
        return httpx.Response(500, json={"detail": "Internal Server Error"})

    async def forward_once(
        start_tracker: forwarder._PostRetryTracker,
    ) -> forwarder.SubagentForwardState:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://ap"
        ) as client:
            return await forwarder._forward_available_subagents(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                transcript_path=transcript_path,
                # Re-read every pass, as the forwarder loop does.
                state=forwarder._read_subagent_forward_state(bridge_dir),
                agent_name="claude-native-ui",
                start_retry_tracker=start_tracker,
                item_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            )

    tracker = forwarder._PostRetryTracker(
        base_delay_s=0.0, max_delay_s=0.0, max_permanent_attempts=1, transient_budget_s=0.5
    )
    for _ in range(2):
        await forward_once(tracker)
        # Other posts get through for the next second.
        tracker.clear("other")
        clock.now += 1.0
        tracker.clear("other")
        clock.now += 1.0
    parked = forwarder._read_subagent_forward_state(bridge_dir).subagents
    assert parked["budget1"].child_conversation_id == ""
    assert parked["reject1"].child_conversation_id == ""
    assert parked["child1"].child_conversation_id == ""  # parked with its parent
    posted = len(starts)
    await forward_once(tracker)
    assert len(starts) == posted, "a parked start was re-posted in the same run"

    monkeypatch.setattr(forwarder, "_FORWARDER_RUN_ID", "the-next-run")
    healthy = True
    registered = (await forward_once(forwarder._PostRetryTracker(base_delay_s=0.0))).subagents
    forwarder._reset_forward_health()
    assert starts[posted:] == ["budget1", "child1"]
    assert registered["budget1"].child_conversation_id == "conv_child_budget1"
    assert registered["child1"].child_conversation_id == "conv_child_child1"
    assert registered["reject1"].child_conversation_id == ""


@pytest.mark.asyncio
async def test_timed_out_batch_is_split_not_dropped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch whose POST never got a response is re-driven item by item.

    A read timeout on a 100-item batch is usually the batch's own size against
    the flat post timeout, so retrying the same payload cannot clear it. The
    server never rejected the items, so they must be split rather than
    dead-lettered.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-split.jsonl").write_text("{}\n", encoding="utf-8")
    items = [
        ClaudeTranscriptItem(
            source_id=f"item-{index}",
            item_type="message",
            data={"role": "assistant", "content": [{"type": "text", "text": f"m{index}"}]},
            response_id="resp-split",
        )
        for index in range(3)
    ]
    read_result = TranscriptReadResult(
        line_cursor=1,
        byte_offset=30,
        current_response_id=None,
        items=items,
        record_items=(TranscriptRecordItems(next_byte_offset=30, items=tuple(items)),),
    )
    monkeypatch.setattr(
        forwarder,
        "read_transcript_items_from_offset",
        lambda *args, **kwargs: read_result,
    )
    entry = forwarder.SubagentEntry(
        subagent_id="split",
        child_conversation_id="conv_child_split",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"split": entry}),
    )
    batch_attempts = 0
    individual_source_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal batch_attempts
        body = json.loads(request.content.decode("utf-8"))
        if isinstance(body, list):
            batch_attempts += 1
            raise httpx.ReadTimeout("batch too large for the post budget", request=request)
        if isinstance(body, dict) and body.get("type") == "external_conversation_item":
            individual_source_ids.append(body["data"]["source_id"])
        return httpx.Response(204)

    retry_tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    monkeypatch.setattr(forwarder, "_SUBAGENT_BATCH_MAX_TRANSIENT_ATTEMPTS", 2)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        for _ in range(3):
            await forwarder._forward_one_subagent(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                subagents_dir=subagents_dir,
                entry=checkpoint.state.subagents["split"],
                agent_name="claude-native-ui",
                checkpoint=checkpoint,
                item_retry_tracker=retry_tracker,
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                batch_capability=forwarder._SessionEventBatchCapability(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

    assert batch_attempts == 2
    assert individual_source_ids == [item.source_id for item in items]
    assert not (bridge_dir / "dead_letter.jsonl").exists()
    updated = checkpoint.state.subagents["split"]
    assert updated.byte_offset == 30
    assert updated.seen_source_ids == tuple(item.source_id for item in items)


@pytest.mark.asyncio
async def test_a_rate_limited_batch_is_retried_whole_instead_of_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch that runs out of attempts on 429s is retried whole once the limit lifts.

    Splitting it would answer a rate limit with one post per item.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir()
    (subagents_dir / "agent-limited.jsonl").write_text("{}\n", encoding="utf-8")
    items = [
        ClaudeTranscriptItem(
            source_id=f"item-{index}",
            item_type="message",
            data={"role": "assistant", "content": [{"type": "text", "text": f"m{index}"}]},
            response_id="resp-limited",
        )
        for index in range(3)
    ]
    read_result = TranscriptReadResult(
        line_cursor=1,
        byte_offset=30,
        current_response_id=None,
        items=items,
        record_items=(TranscriptRecordItems(next_byte_offset=30, items=tuple(items)),),
    )
    monkeypatch.setattr(
        forwarder,
        "read_transcript_items_from_offset",
        lambda *args, **kwargs: read_result,
    )
    entry = forwarder.SubagentEntry(
        subagent_id="limited",
        child_conversation_id="conv_child_limited",
    )
    checkpoint = forwarder._SubagentStateCheckpoint(
        bridge_dir,
        forwarder.SubagentForwardState(subagents={"limited": entry}),
    )
    rate_limited = True
    batch_posts = 0
    item_posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal batch_posts, item_posts
        body = json.loads(request.content.decode("utf-8"))
        if isinstance(body, list):
            batch_posts += 1
        elif body.get("type") == "external_conversation_item":
            item_posts += 1
        if rate_limited:
            return httpx.Response(429)
        if isinstance(body, list):
            return httpx.Response(
                202,
                json=[
                    {"queued": False, "item_id": f"item-{index}"} for index, _ in enumerate(body)
                ],
            )
        return httpx.Response(204)

    retry_tracker = forwarder._PostRetryTracker(base_delay_s=0.0)
    monkeypatch.setattr(forwarder, "_SUBAGENT_BATCH_MAX_TRANSIENT_ATTEMPTS", 2)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:

        async def forward_once() -> None:
            await forwarder._forward_one_subagent(
                client=client,
                parent_session_id="conv_parent",
                bridge_dir=bridge_dir,
                subagents_dir=subagents_dir,
                entry=checkpoint.state.subagents["limited"],
                agent_name="claude-native-ui",
                checkpoint=checkpoint,
                item_retry_tracker=retry_tracker,
                status_retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
                batch_capability=forwarder._SessionEventBatchCapability(),
                status_capability=forwarder._SubagentStatusCapability(),
            )

        for _ in range(3):
            await forward_once()
        assert (batch_posts, item_posts) == (3, 0)
        rate_limited = False
        await forward_once()

    assert (batch_posts, item_posts) == (4, 0)
    assert not (bridge_dir / "dead_letter.jsonl").exists()
    assert checkpoint.state.subagents["limited"].seen_source_ids == tuple(
        item.source_id for item in items
    )
