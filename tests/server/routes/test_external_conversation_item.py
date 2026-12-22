"""Tests for externally-forwarded conversation-item parsing."""

import pytest

from omnigent.entities import ConversationItem, MessageData
from omnigent.server.routes.sessions import (
    _merge_pending_file_blocks,
    _parse_external_conversation_item,
)
from omnigent.server.schemas import SessionEventInput


def test_native_message_stream_id_survives_snapshot_serialization() -> None:
    """The completed item durably identifies the preview stream it replaces."""
    parsed = _parse_external_conversation_item(
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {
                    "role": "assistant",
                    "agent": "codex",
                    "content": [{"type": "output_text", "text": "done"}],
                },
                "response_id": "turn_1",
                "message_id": "codex:thread_1:turn_1:agentMessage:item_1",
            },
        )
    )

    assert isinstance(parsed.data, MessageData)
    assert parsed.data.stream_message_id == "codex:thread_1:turn_1:agentMessage:item_1"
    persisted = ConversationItem(
        id="item_1",
        type=parsed.type,
        status="completed",
        response_id=parsed.response_id,
        created_at=1,
        data=parsed.data,
    )
    assert persisted.to_api_dict()["stream_message_id"] == (
        "codex:thread_1:turn_1:agentMessage:item_1"
    )


def test_native_message_phase_survives_snapshot_serialization() -> None:
    """Codex's commentary/answer label reaches the web UI on reload and live broadcast."""
    parsed = _parse_external_conversation_item(
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {
                    "role": "assistant",
                    "agent": "codex-native-ui",
                    "content": [{"type": "output_text", "text": "Checking the tests."}],
                    "phase": "commentary",
                },
                "response_id": "turn_1",
            },
        )
    )

    persisted = ConversationItem(
        id="item_1",
        type=parsed.type,
        status="completed",
        response_id=parsed.response_id,
        created_at=1,
        data=parsed.data,
    )
    assert persisted.to_api_dict()["phase"] == "commentary"


@pytest.mark.parametrize("has_native_image", [False, True])
def test_native_image_echo_keeps_other_uploaded_files(has_native_image: bool) -> None:
    native_image = {"type": "input_image", "file_id": "native_image"}
    text = {"type": "input_text", "text": "compare these"}
    item = _parse_external_conversation_item(
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "response_id": "turn_images",
                "item_data": {
                    "role": "user",
                    "content": [native_image, text] if has_native_image else [text],
                },
            },
        )
    )
    image = {"type": "input_image", "file_id": "uploaded_image", "filename": "image.png"}
    document = {"type": "input_file", "file_id": "uploaded_document", "filename": "document.pdf"}
    merged = _merge_pending_file_blocks(
        item, [image, document, text], text_matched=True, claude_echo=True
    )

    assert isinstance(merged.data, MessageData)
    assert [block for block in merged.data.content if block["type"] == "input_image"] == [image]
    assert [block for block in merged.data.content if block["type"] == "input_file"] == [document]
    assert merged.data.content[-1] == text


@pytest.mark.parametrize(
    "native_count,text_matched,expected_source",
    [
        (0, True, "pending"),
        (1, True, "pending"),
        (2, True, "pending"),
        (3, True, "native"),
        (1, False, "native"),
    ],
)
def test_native_image_echo_restores_the_complete_mixed_image_batch(
    native_count: int, text_matched: bool, expected_source: str
) -> None:
    png = {"type": "input_image", "file_id": "uploaded_png", "filename": "image.png"}
    svg = {"type": "input_image", "file_id": "uploaded_svg", "filename": "diagram.svg"}
    text = {"type": "input_text", "text": "compare these"}
    native = [
        {"type": "input_image", "file_id": f"native_{index}"} for index in range(native_count)
    ]
    item = _parse_external_conversation_item(
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "response_id": "turn_images",
                "item_data": {"role": "user", "content": [*native, text]},
            },
        )
    )
    merged = _merge_pending_file_blocks(
        item, [png, svg, text], text_matched=text_matched, claude_echo=True
    )
    assert isinstance(merged.data, MessageData)
    assert merged.data.content == (
        [png, svg, text] if expected_source == "pending" else [*native, text]
    )
