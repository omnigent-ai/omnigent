"""Compaction exports preserve retained context and reject incomplete boundaries."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from omnigent.inner.claude_compaction import ClaudeCompactionTranscript


@pytest.mark.parametrize("preservation", ["messages", "segment", "none"])
@pytest.mark.parametrize("anchor", ["summary", "boundary"])
def test_compaction_retains_messages_in_context_order(preservation: str, anchor: str) -> None:
    transcript = ClaudeCompactionTranscript()
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "abc"},
    }
    for uuid, content in [("old", "discarded"), ("retained", [image])]:
        transcript.observe({"type": "user", "uuid": uuid, "message": {"content": content}})
    metadata = {"trigger": "manual"}
    if preservation == "messages":
        metadata["preserved_messages"] = {"anchor_uuid": anchor, "uuids": ["retained"]}
    elif preservation == "segment":
        metadata["preserved_segment"] = {
            "anchor_uuid": anchor,
            "head_uuid": "retained",
            "tail_uuid": "retained",
        }
    transcript.observe(
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "compact_metadata": metadata,
        }
    )
    assert transcript.checkpoint_since(0) is None
    transcript.observe(
        {"type": "user", "uuid": "summary", "isSynthetic": True, "message": {"content": "summary"}}
    )
    transcript.observe({"type": "assistant", "uuid": "next", "message": {"content": "continued"}})
    expected = ["summary"]
    if preservation != "none":
        expected.insert(0 if anchor == "boundary" else 1, [image])
    expected.append("continued")
    checkpoint = transcript.checkpoint_since(0)
    assert checkpoint is not None
    assert [entry["content"] for entry in checkpoint] == expected
    assert transcript.checkpoint_since(transcript.generation) is None


@pytest.mark.parametrize(
    "incomplete",
    ["status", "missing_summary", "empty_summary", "bad_metadata"],
)
def test_incomplete_compaction_never_exports_old_or_empty_context(incomplete: str) -> None:
    transcript = ClaudeCompactionTranscript()
    transcript.observe({"type": "user", "uuid": "old", "message": {"content": "old history"}})
    if incomplete == "status":
        transcript.observe({"type": "system", "subtype": "status", "status": "compacting"})
    else:
        metadata = {}
        if incomplete == "bad_metadata":
            metadata["preserved_messages"] = "unknown-format"
        transcript.observe(
            {
                "type": "system",
                "subtype": "compact_boundary",
                "uuid": "boundary",
                "compact_metadata": metadata,
            }
        )
        if incomplete != "missing_summary":
            transcript.observe(
                {
                    "type": "user",
                    "uuid": "summary",
                    "isSynthetic": True,
                    "message": {"content": "" if incomplete == "empty_summary" else "summary"},
                }
            )
    assert transcript.checkpoint_since(0) is None


@pytest.mark.parametrize("resumption", ["result", "user", "assistant"])
def test_abandoned_boundary_does_not_drop_later_retained_messages(resumption: str) -> None:
    transcript = ClaudeCompactionTranscript()
    transcript.observe({"type": "system", "subtype": "compact_boundary", "uuid": "abandoned"})
    if resumption == "result":
        transcript.observe({"type": "result"})
    message_type = "assistant" if resumption == "assistant" else "user"
    transcript.observe(
        {"type": message_type, "uuid": "continued", "message": {"content": "still needed"}}
    )
    assert transcript.checkpoint_since(0) is None
    transcript.observe(
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "next-boundary",
            "compact_metadata": {
                "preserved_messages": {"anchor_uuid": "summary", "uuids": ["continued"]}
            },
        }
    )
    transcript.observe(
        {"type": "user", "uuid": "summary", "isSynthetic": True, "message": {"content": "summary"}}
    )
    assert transcript.checkpoint_since(1) == [
        {"type": "message", "role": "user", "content": "summary"},
        {"type": "message", "role": message_type, "content": "still needed"},
    ]


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("id_field", ["uuids", "all_uuids"])
def test_unstreamed_retained_records_do_not_block_the_checkpoint(
    id_field: str, resumed: bool
) -> None:
    """Retained IDs include hook summaries and attachments the CLI never streams.

    A resumed client's context also holds messages from before it started, so
    there an unobserved record withholds the checkpoint instead.
    """
    transcript = ClaudeCompactionTranscript(resumed=resumed)
    transcript.observe({"type": "user", "uuid": "seen", "message": {"content": "Read @file.txt"}})
    transcript.observe({"type": "assistant", "uuid": "reply", "message": {"content": "done"}})
    preserved = {"anchor_uuid": "summary", "uuids": ["seen"]}
    preserved[id_field] = ["seen", "unstreamed-hook-summary", "reply"]
    transcript.observe(
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "file-boundary",
            "compact_metadata": {"preserved_messages": preserved},
        }
    )
    transcript.observe(
        {"type": "user", "uuid": "summary", "isSynthetic": True, "message": {"content": "summary"}}
    )
    if resumed:
        assert transcript.checkpoint_since(0) is None
        return
    assert transcript.checkpoint_since(0) == [
        {"type": "message", "role": "user", "content": "summary"},
        {"type": "message", "role": "user", "content": "Read @file.txt"},
        {"type": "message", "role": "assistant", "content": "done"},
    ]


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ("kept-2", ["summary", "kept-1", "kept-2"]),
        ("hook-summary", ["summary", "kept-1", "kept-2"]),
    ],
)
def test_retained_segment_spans_head_to_tail_or_boundary(tail: str, expected: list[str]) -> None:
    transcript = ClaudeCompactionTranscript()
    for uuid in ["old", "kept-1", "kept-2"]:
        transcript.observe({"type": "user", "uuid": uuid, "message": {"content": uuid}})
    _compact(transcript, {"anchor_uuid": "summary", "head_uuid": "kept-1", "tail_uuid": tail})
    checkpoint = transcript.checkpoint_since(0)
    assert checkpoint is not None
    assert [entry["content"] for entry in checkpoint] == expected


@pytest.mark.parametrize(("head", "tail"), [("unseen", "kept"), ("kept", "old")])
def test_inconsistent_retained_segment_withholds_the_checkpoint(head: str, tail: str) -> None:
    """An unseen head or a tail before the head cannot be trusted, and must not raise."""
    transcript = ClaudeCompactionTranscript()
    for uuid in ["old", "kept"]:
        transcript.observe({"type": "user", "uuid": uuid, "message": {"content": uuid}})
    _compact(transcript, {"anchor_uuid": "summary", "head_uuid": head, "tail_uuid": tail})
    assert transcript.checkpoint_since(0) is None


def _compact(transcript: ClaudeCompactionTranscript, segment: dict[str, str]) -> None:
    transcript.observe(
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "compact_metadata": {"preserved_segment": segment},
        }
    )
    transcript.observe(
        {"type": "user", "uuid": "summary", "isSynthetic": True, "message": {"content": "summary"}}
    )


def test_multiple_compactions_only_export_the_latest_complete_boundary() -> None:
    transcript = ClaudeCompactionTranscript()
    for number in range(2):
        transcript.observe(
            {"type": "system", "subtype": "compact_boundary", "uuid": f"boundary-{number}"}
        )
        transcript.observe(
            {
                "type": "user",
                "uuid": f"summary-{number}",
                "isSynthetic": True,
                "message": {"content": f"summary {number}"},
            }
        )
    assert transcript.checkpoint_since(0) == [
        {"type": "message", "role": "user", "content": "summary 1"}
    ]
    transcript.observe({"type": "system", "subtype": "compact_boundary", "uuid": "incomplete"})
    assert transcript.checkpoint_since(0) is None


def test_subagent_compaction_does_not_replace_parent_context() -> None:
    transcript = ClaudeCompactionTranscript()
    transcript.observe(
        {"type": "system", "subtype": "compact_boundary", "parent_tool_use_id": "agent-call"}
    )
    transcript.observe(
        {
            "type": "user",
            "uuid": "summary",
            "isSynthetic": True,
            "parent_tool_use_id": "agent-call",
            "message": {"content": "subagent summary"},
        }
    )
    assert transcript.generation == 0
    assert transcript.checkpoint_since(0) is None


def test_custom_transport_preserves_permission_routing_and_live_stderr_callback() -> None:
    from claude_agent_sdk import ClaudeAgentOptions

    from omnigent.inner.claude_compaction import compaction_transport

    async def gate(*args):
        raise AssertionError("transport construction must not invoke the permission gate")

    options = ClaudeAgentOptions(can_use_tool=gate)
    transcript = ClaudeCompactionTranscript()
    transport = compaction_transport(options, transcript)
    assert transport._options.permission_prompt_tool_name == "stdio"
    assert options.permission_prompt_tool_name is None
    lines = []
    options.stderr = lines.append
    transport._options.stderr("connected")
    options.stderr = None
    transport._options.stderr("closed")
    assert lines == ["connected"]


@pytest.mark.parametrize(
    "outcome",
    [
        "accept",
        "decline",
        "cancel",
        "cli_cancel",
        "close",
        "force_close",
        "force_close_other_loop",
    ],
)
async def test_transport_answers_mcp_forms_without_blocking_other_control_frames(
    monkeypatch, outcome
) -> None:
    from types import SimpleNamespace

    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from omnigent.inner.claude_compaction import compaction_transport
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor

    started, release, finished, written = (asyncio.Event() for _ in range(4))
    request = {"subtype": "elicitation", "message": "Which environment?"}
    unrelated = [
        {
            "type": "control_request",
            "request_id": "permission",
            "request": {"subtype": "can_use_tool"},
        },
        {"type": "control_cancel_request", "request_id": "permission"},
    ]
    responses = []
    verdict = {"action": outcome}
    if outcome == "accept":
        verdict["content"] = {"answer": "prod"}

    async def answer(payload):
        assert payload == request
        started.set()
        try:
            await release.wait()
            return verdict
        finally:
            finished.set()

    async def frames(self):
        yield {"type": "control_request", "request_id": "form", "request": request}
        await started.wait()
        for frame in unrelated:
            yield frame
        if outcome == "cli_cancel":
            yield {"type": "control_cancel_request", "request_id": "form"}

    async def write(self, data):
        responses.append(json.loads(data))
        written.set()

    monkeypatch.setattr(SubprocessCLITransport, "read_messages", frames)
    monkeypatch.setattr(SubprocessCLITransport, "write", write)
    monkeypatch.setattr(SubprocessCLITransport, "close", AsyncMock())
    transport = compaction_transport(
        ClaudeAgentOptions(), ClaudeCompactionTranscript(), elicitation_handler=answer
    )
    try:
        async with asyncio.timeout(2):
            assert [frame async for frame in transport.read_messages()] == unrelated
            assert not responses
            if outcome in ("cli_cancel", "close", "force_close", "force_close_other_loop"):
                if outcome.startswith("force_close"):
                    client = SimpleNamespace(_transport=transport, _query=None)
                    cleanup = ClaudeSDKExecutor._force_close_client(client)
                    if outcome == "force_close_other_loop":
                        await asyncio.to_thread(asyncio.run, cleanup)
                    else:
                        await asyncio.create_task(cleanup)
                else:
                    await transport.close()
                await finished.wait()
                assert not responses
            else:
                release.set()
                await written.wait()
                assert responses == [
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "success",
                            "request_id": "form",
                            "response": verdict,
                        },
                    }
                ]
    finally:
        await transport.close()


@pytest.mark.parametrize("finish", ["answer", "cancel", "close"])
async def test_duplicate_inflight_elicitation_keeps_original_request(monkeypatch, finish) -> None:
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from omnigent.inner.claude_compaction import compaction_transport

    started = {key: asyncio.Event() for key in ("a", "b")}
    released = {key: asyncio.Event() for key in ("a", "b")}
    finished = {key: asyncio.Event() for key in ("a", "b")}
    calls: list[str] = []
    replies: list[dict] = []
    written = asyncio.Event()

    async def answer(request):
        key = request["message"]
        calls.append(key)
        started[key].set()
        try:
            await released[key].wait()
            return {"action": "accept", "content": {"answer": key}}
        finally:
            finished[key].set()

    async def frames(self):
        def request(key):
            return {
                "type": "control_request",
                "request_id": key,
                "request": {"subtype": "elicitation", "message": key},
            }

        yield request("a")
        await started["a"].wait()
        yield request("a")
        await asyncio.sleep(0)
        yield request("b")
        await started["b"].wait()
        if finish == "answer":
            released["a"].set()
            await written.wait()
        elif finish == "cancel":
            yield {"type": "control_cancel_request", "request_id": "a"}
            await finished["a"].wait()
        yield {"type": "control_cancel_request", "request_id": "b"}
        await finished["b"].wait()

    async def write(self, data):
        replies.append(json.loads(data))
        written.set()

    monkeypatch.setattr(SubprocessCLITransport, "read_messages", frames)
    monkeypatch.setattr(SubprocessCLITransport, "write", write)
    monkeypatch.setattr(SubprocessCLITransport, "close", AsyncMock())
    transport = compaction_transport(
        ClaudeAgentOptions(), ClaudeCompactionTranscript(), elicitation_handler=answer
    )
    try:
        async with asyncio.timeout(2):
            assert [frame async for frame in transport.read_messages()] == []
            await transport.close()
            assert calls == ["a", "b"]
            assert all(event.is_set() for event in finished.values())
            assert replies == (
                [
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "success",
                            "request_id": "a",
                            "response": {"action": "accept", "content": {"answer": "a"}},
                        },
                    }
                ]
                if finish == "answer"
                else []
            )
    finally:
        for event in released.values():
            event.set()
        await transport.close()
