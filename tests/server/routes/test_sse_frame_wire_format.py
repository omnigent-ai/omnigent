"""Wire-format equivalence for the SSE live-stream serializer.

The live stream moved from ``_format_sse(type, model_dump())`` (dict tree
walked twice) to ``_format_sse_json(type, model_dump_json())``. The two
differ in whitespace and in non-ASCII escaping, so these tests compare the
parsed JSON payloads, which is what SSE clients observe.
"""

from __future__ import annotations

import asyncio
import json
import types
import typing
from collections.abc import AsyncGenerator
from typing import Any, Literal, Union, cast, get_args, get_origin

import pytest
from pydantic import BaseModel, TypeAdapter

from omnigent.runtime import session_stream
from omnigent.server.routes._sessions.helpers import (
    _format_sse_json,
    _serialize_stream_event_json,
)
from omnigent.server.routes.sessions import _stream_live_events
from omnigent.server.schemas import ServerStreamEvent

_ADAPTER: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)
_UNION_MEMBERS: tuple[type[BaseModel], ...] = get_args(get_args(ServerStreamEvent)[0])
_SESSION_ID = "conv_sse_wire_format"


def _sample_for_annotation(annotation: Any, depth: int = 0) -> Any:
    """Return a minimal valid value for a required field annotation."""
    if depth > 4 or annotation is type(None):
        return None
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Literal:
        return args[0]
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in args if arg is not type(None)]
        return _sample_for_annotation(non_none[0], depth + 1) if non_none else None
    if origin is typing.Annotated:
        return _sample_for_annotation(args[0], depth + 1)
    if annotation is str:
        return "x"
    if annotation is bool:
        return False
    if annotation is int:
        return 0
    if annotation is float:
        return 0.0
    if origin is list:
        return []
    if origin is dict or annotation is dict:
        return {}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {
            name: _sample_for_annotation(field.annotation, depth + 1)
            for name, field in annotation.model_fields.items()
            if field.is_required()
        }
    return None


def _minimal_event(member: type[BaseModel]) -> dict[str, Any]:
    event: dict[str, Any] = {
        name: _sample_for_annotation(field.annotation)
        for name, field in member.model_fields.items()
        if field.is_required()
    }
    event["type"] = get_args(member.model_fields["type"].annotation)[0]
    return event


def _legacy_payload(event: dict[str, Any]) -> tuple[str, Any]:
    """Return ``(event_type, legacy_parsed_payload)`` via the pre-change path."""
    validated = _ADAPTER.validate_python(event)
    return validated.type, json.loads(json.dumps(validated.model_dump()))


def _parse_frame(frame: str) -> tuple[str, str, Any]:
    event_line, data_line, blank, *rest = frame.split("\n")
    assert event_line.startswith("event: ")
    assert data_line.startswith("data: ")
    assert (blank, rest) == ("", [""]), f"frame must end with exactly two newlines: {frame!r}"
    return event_line[len("event: ") :], data_line[len("data: ") :], json.loads(data_line[6:])


@pytest.mark.parametrize(
    "member",
    _UNION_MEMBERS,
    ids=[get_args(member.model_fields["type"].annotation)[0] for member in _UNION_MEMBERS],
)
def test_every_union_variant_matches_legacy_wire_payload(member: type[BaseModel]) -> None:
    event = _minimal_event(member)
    legacy_type, legacy_payload = _legacy_payload(event)

    validated = _ADAPTER.validate_python(event)
    frame = _format_sse_json(validated.type, _serialize_stream_event_json(validated))

    parsed_type, data_text, parsed_payload = _parse_frame(frame)
    assert parsed_type == legacy_type
    assert parsed_payload == legacy_payload
    assert "\n" not in data_text


def test_key_event_types_match_legacy_wire_payload() -> None:
    """Realistic streaming events, including None-valued and nested fields."""
    events: list[dict[str, Any]] = [
        {
            "type": "response.output_text.delta",
            "delta": "partial token",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
        },
        {
            "type": "response.output_item.done",
            "output_index": 2,
            "item": {
                "type": "message",
                "id": "msg_2",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": 'line one\nline "two"',
                        "annotations": [],
                    }
                ],
            },
        },
        {"type": "session.heartbeat"},
    ]
    for event in events:
        legacy_type, legacy_payload = _legacy_payload(event)
        validated = _ADAPTER.validate_python(event)
        parsed_type, _, parsed_payload = _parse_frame(
            _format_sse_json(validated.type, _serialize_stream_event_json(validated))
        )
        assert parsed_type == legacy_type
        assert parsed_payload == legacy_payload


def test_non_ascii_text_round_trips_as_utf8() -> None:
    text = 'héllo 你好 🎉 — \u2028 ok "quoted" back\\slash\ttab'
    event = {
        "type": "response.output_text.delta",
        "delta": text,
        "item_id": "msg_utf8",
        "output_index": 0,
        "content_index": 0,
    }
    validated = _ADAPTER.validate_python(event)
    frame = _format_sse_json(validated.type, _serialize_stream_event_json(validated))

    # The wire body is UTF-8 bytes; the frame must survive an encode/decode.
    wire_bytes = frame.encode("utf-8")
    _, _, parsed_payload = _parse_frame(wire_bytes.decode("utf-8"))
    assert parsed_payload["delta"] == text
    assert parsed_payload == _legacy_payload(event)[1]


def test_nested_item_dicts_keep_structure_and_key_order() -> None:
    event = {
        "type": "response.output_item.done",
        "output_index": 0,
        "item": {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "shell",
            "arguments": json.dumps({"cmd": ["ls", "-la"], "cwd": "/tmp/é"}),
            "status": "completed",
        },
    }
    validated = _ADAPTER.validate_python(event)
    payload_json = _serialize_stream_event_json(validated)
    legacy_payload = _legacy_payload(event)[1]
    assert json.loads(payload_json) == legacy_payload
    assert list(json.loads(payload_json)) == list(legacy_payload)


def test_lone_surrogate_falls_back_to_legacy_escaping() -> None:
    """The Rust serializer rejects lone surrogates; the fallback must not break the stream."""
    event = {
        "type": "response.output_text.delta",
        "delta": "bad \ud800 surrogate",
        "item_id": "msg_surrogate",
        "output_index": 0,
        "content_index": 0,
    }
    validated = _ADAPTER.validate_python(event)
    payload_json = _serialize_stream_event_json(validated)
    assert json.loads(payload_json) == _legacy_payload(event)[1]
    assert "\\ud800" in payload_json


def test_format_sse_json_frame_shape() -> None:
    assert _format_sse_json("response.created", '{"type":"response.created"}') == (
        'event: response.created\ndata: {"type":"response.created"}\n\n'
    )


@pytest.mark.asyncio
async def test_live_stream_yields_legacy_equivalent_frame() -> None:
    """End to end: a published event reaches the SSE generator as an equivalent frame."""

    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    session_stream._subscribers.clear()
    event = {
        "type": "response.output_text.delta",
        "delta": "stream ✓ 你好",
        "item_id": "msg_live",
        "output_index": 0,
        "content_index": 0,
    }
    gen = cast(
        AsyncGenerator[str, None],
        _stream_live_events(_ConnectedRequest(), _SESSION_ID),  # type: ignore[arg-type]
    )
    try:
        heartbeat = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert "session.heartbeat" in heartbeat
        session_stream.publish(_SESSION_ID, event)
        frame = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
    finally:
        await gen.aclose()
        session_stream._subscribers.clear()

    parsed_type, _, parsed_payload = _parse_frame(frame)
    assert parsed_type == "response.output_text.delta"
    assert parsed_payload == _legacy_payload(event)[1]
