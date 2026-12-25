"""Characterize persisted conversation output at the runner relay boundary.

The relay converts runner SSE events into durable conversation items through the
shared :mod:`omnigent.runtime.conversation_events` helpers. These tests drive the
real conversion and relay with an in-memory store and a mock runner stream, pinning
item types, response and tool pairing, text segmentation, and the order of persistence
before publication.
"""

from __future__ import annotations

import json
import os
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from omnigent.entities import ConversationItem
from omnigent.server.routes._sessions import helpers, orchestration


class RecordingStore:
    """Replace external storage only; event conversion and the relay stay real."""

    def __init__(self) -> None:
        self.items: list[ConversationItem] = []
        self.fail_append = False

    def append(self, session_id: str, items: list[Any]) -> list[ConversationItem]:
        if self.fail_append:
            raise OSError("storage unavailable")
        persisted = [
            ConversationItem(id=uuid4().hex, created_at=0, **item.model_dump()) for item in items
        ]
        self.items.extend(persisted)
        return persisted

    def get_conversation(self, session_id: str) -> None:
        return None


def tool_event(kind: str = "function_call", **fields: Any) -> dict[str, Any]:
    return {
        "type": "response.output_item.done",
        "item": {
            "type": kind,
            "status": "completed",
            "agent": "runner-test",
            "name": "calculator",
            "arguments": '{"expression":"6 * 7"}',
            "call_id": "call-1",
            **fields,
        },
    }


async def relay(events: list[dict[str, Any]]) -> tuple[RecordingStore, list[dict[str, Any]]]:
    """Run one relay pass over ``events`` and return the store and published events."""
    session_id = uuid4().hex
    store = RecordingStore()
    body = "".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    published: list[dict[str, Any]] = []
    # The model transport and stream subscribers sit outside the conversion under test.
    with (
        patch.dict(os.environ, {"OMNIGENT_DISABLE_TELEMETRY": "true"}),
        patch.object(
            helpers.session_stream,
            "publish",
            side_effect=lambda session, event: published.append(event),
        ),
    ):
        async with httpx.AsyncClient(base_url="http://runner-test", transport=transport) as client:
            await orchestration._relay_runner_stream_once(session_id, client, store)
    return store, published


def test_only_completed_tool_calls_are_persistent() -> None:
    for status in ("action_required", "in_progress"):
        assert (
            helpers._extract_persistent_item_from_sse(tool_event(status=status), "turn-1") is None
        )
    item = helpers._extract_persistent_item_from_sse(tool_event(), "turn-1")
    assert item is not None
    assert item.type == "function_call"
    assert item.response_id == "turn-1"
    assert item.data.model_dump(exclude_none=True) == {
        "agent": "runner-test",
        "name": "calculator",
        "arguments": '{"expression":"6 * 7"}',
        "call_id": "call-1",
    }
    assert helpers._extract_persistent_item_from_sse({"type": "response.completed"}) is None
    assert helpers._extract_persistent_item_from_sse(tool_event(arguments=None)) is None


def test_compaction_error_resource_and_routing_items() -> None:
    compact = helpers._extract_persistent_item_from_sse(
        {
            "type": "compaction",
            "summary": "Earlier work",
            "last_item_id": "item-1",
            "token_count": 3,
        }
    )
    assert compact is not None
    assert compact.type == "compaction"
    assert compact.data.summary == "Earlier work"
    assert compact.response_id.startswith("compact_")

    error = helpers._error_item_from_sse(
        {
            "type": "response.failed",
            "response": {
                "id": "turn-1",
                "error": {
                    "code": "broken",
                    "message": "Failed",
                    "title": "Fix",
                    "remediation": "Retry",
                },
            },
        }
    )
    assert error is not None
    assert error.response_id == "turn-1"
    assert error.data.model_dump(exclude_none=True) == {
        "source": "execution",
        "code": "broken",
        "message": "Failed",
        "title": "Fix",
        "remediation": "Retry",
    }
    # A bare response.error before response.in_progress is a startup signal, not a turn item.
    assert (
        helpers._error_item_from_sse(
            {"type": "response.error", "error": {"code": "broken", "message": "Failed"}}
        )
        is None
    )

    for kind in ("created", "deleted"):
        event = {
            "type": "session.resource." + kind,
            "resource": {"id": "terminal-1", "type": "terminal"},
            "resource_id": "terminal-1",
            "resource_type": "terminal",
        }
        resource = helpers._resource_event_item_from_sse("session-1", event)
        assert resource is not None
        assert resource.type == "resource_event"
        assert resource.response_id == "session-1"
        assert resource.data.resource_id == "terminal-1"
        assert resource.data.event_type == event["type"]
    assert (
        helpers._resource_event_item_from_sse(
            "session-1",
            {"type": "session.resource.deleted", "resource_id": "", "resource_type": "terminal"},
        )
        is None
    )

    routing = helpers._routing_decision_item_from_sse(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "routing_decision",
                "model": "runner-test",
                "applied": True,
                "rationale": "Test",
            },
        }
    )
    assert routing is not None
    assert routing.type == "routing_decision"
    assert routing.data.model == "runner-test"
    assert routing.response_id.startswith("routing_")


async def test_text_tool_interleaving_and_cross_response_pairing() -> None:
    store, _ = await relay(
        [
            {"type": "response.in_progress", "response": {"id": "turn-1", "model": "runner-test"}},
            {"type": "response.output_text.delta", "delta": "Before tool"},
            tool_event(),
            {"type": "response.in_progress", "response": {"id": "turn-2", "model": "runner-test"}},
            tool_event("function_call_output", output="42"),
            {"type": "response.output_text.delta", "delta": "After tool"},
            {"type": "response.completed", "response": {"id": "turn-2"}},
        ]
    )
    assert [item.type for item in store.items] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert [item.response_id for item in store.items] == ["turn-1", "turn-1", "turn-1", "turn-2"]
    assert store.items[0].data.content == [{"type": "output_text", "text": "Before tool"}]
    assert store.items[2].data.output == "42"
    assert store.items[3].data.content == [{"type": "output_text", "text": "After tool"}]


async def test_message_scoped_deltas_are_not_persisted_twice() -> None:
    store, _ = await relay(
        [
            {"type": "response.in_progress", "response": {"id": "turn-1", "model": "runner-test"}},
            {
                "type": "response.output_text.delta",
                "message_id": "message-1",
                "delta": "Native text",
            },
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "message",
                    "role": "assistant",
                    "agent": "runner-test",
                    "content": [{"type": "output_text", "text": "Native text"}],
                },
            },
            {"type": "response.completed", "response": {"id": "turn-1"}},
        ]
    )
    assert len(store.items) == 1
    assert store.items[0].data.content == [{"type": "output_text", "text": "Native text"}]


@pytest.mark.parametrize("kind", ["completed", "failed", "cancelled", "incomplete"])
async def test_all_terminal_events_flush_text_before_publication(kind: str) -> None:
    store, published = await relay(
        [
            {"type": "response.in_progress", "response": {"id": "turn-1", "model": "runner-test"}},
            {"type": "response.output_text.delta", "delta": "Partial text"},
            {"type": "response." + kind, "response": {"id": "turn-1"}},
        ]
    )
    assert len(store.items) == 1
    assert store.items[0].data.content == [{"type": "output_text", "text": "Partial text"}]
    types = [event["type"] for event in published]
    assert types.index("response.output_item.done") < types.index("response." + kind)


async def test_child_creation_flushes_prior_text() -> None:
    store, _ = await relay(
        [
            {"type": "response.in_progress", "response": {"id": "turn-1", "model": "runner-test"}},
            {"type": "response.output_text.delta", "delta": "Before child"},
            {"type": "session.created", "child_session_id": "child-1"},
            {"type": "response.output_text.delta", "delta": "After child"},
            {"type": "response.completed", "response": {"id": "turn-1"}},
        ]
    )
    assert [item.data.content for item in store.items] == [
        [{"type": "output_text", "text": "Before child"}],
        [{"type": "output_text", "text": "After child"}],
    ]


async def test_relay_joining_mid_segment_persists_the_runner_segment() -> None:
    store, published = await relay(
        [
            {"type": "response.output_text.delta", "delta": " world"},
            {
                "type": "response.completed",
                "response": {"id": "turn-1"},
                "relay_segment": {"text": "Hello world", "response_id": "turn-1", "model_id": "m"},
            },
            {"type": "response.in_progress", "response": {"id": "turn-2", "model": "m"}},
            {"type": "response.output_text.delta", "delta": "Next"},
            {
                "type": "response.completed",
                "response": {"id": "turn-2"},
                "relay_segment": {"text": "Other Next", "response_id": "turn-2", "model_id": "m"},
            },
        ]
    )
    assert [(item.response_id, item.data.content) for item in store.items] == [
        ("turn-1", [{"type": "output_text", "text": "Hello world"}]),
        ("turn-2", [{"type": "output_text", "text": "Next"}]),
    ]
    assert all("relay_segment" not in event for event in published)


def test_runner_segment_carries_text_only_when_wanted() -> None:
    from omnigent.runtime.conversation_events import ConversationEventAccumulator

    events = ConversationEventAccumulator()
    events.observe({"type": "response.in_progress", "response": {"id": "turn-1", "model": "m"}})
    delta = {"type": "response.output_text.delta", "delta": "Before"}
    assert events.runner_segment(delta, True) is None
    assert events.runner_segment(tool_event(), False) is None
    assert events.runner_segment(delta, True) is None
    assert events.runner_segment(tool_event(), True) == {
        "text": "Before",
        "response_id": "turn-1",
        "model_id": "m",
    }
    assert events.runner_segment({"type": "response.completed"}, True) is None


async def test_invalid_and_whitespace_deltas_do_not_create_text_items() -> None:
    store, _ = await relay(
        [
            {"type": "response.in_progress", "response": {"id": "turn-1", "model": "runner-test"}},
            *[
                {"type": "response.output_text.delta", "delta": value}
                for value in (None, 42, "   ")
            ],
            {"type": "response.completed", "response": {"id": "turn-1"}},
        ]
    )
    assert store.items == []


async def test_failed_text_append_preserves_denied_buffer_for_retry() -> None:
    store = RecordingStore()
    store.fail_append = True
    text = ["Denied raw text"]
    with patch.object(helpers.session_stream, "publish"):
        await helpers._flush_relay_text(
            store, "session-1", text, "turn-1", "runner-test", deny_reason="Policy"
        )
        assert text == ["[Denied by policy: Policy]"]
        assert store.items == []
        store.fail_append = False
        await helpers._flush_relay_text(store, "session-1", text, "turn-1", "runner-test")
    assert text == []
    assert store.items[0].data.content == [
        {"type": "output_text", "text": "[Denied by policy: Policy]"}
    ]
