"""A re-posted external item with a ``source_id`` must persist exactly once.

The native transcript forwarders deliver at-least-once: a timed-out POST's
disposition is unknown, so the same item may be re-posted — and leaked
concurrent forwarders tailing one transcript post the same records in
parallel. ``data.source_id`` makes the persist idempotent.
"""

from __future__ import annotations

import base64
import copy
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.native.image_content import CLAUDE_NATIVE_IMAGES_HEADER
from omnigent.runtime import pending_inputs
from omnigent.server.feature_flags import Feature, FeatureFlags
from tests._helpers.statements import recorded_statements
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio


async def _create_session(client: httpx.AsyncClient, name: str) -> str:
    agent = await create_test_agent(client, name=name)
    resp = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _post_item(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    text: str,
    source_id: str | None,
    role: str = "user",
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "item_type": "message",
        "item_data": {
            "role": role,
            "content": [{"type": "input_text", "text": text}],
            **({"agent": "worker"} if role == "assistant" else {}),
        },
        "response_id": "resp_claude_echo",
    }
    if source_id is not None:
        data["source_id"] = source_id
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_conversation_item", "data": data},
    )
    assert resp.status_code in (200, 201, 202), resp.text
    return resp.json()


async def _message_texts(client: httpx.AsyncClient, session_id: str) -> list[str]:
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    return [
        block.get("text", "")
        for item in items
        if item.get("type") == "message"
        for block in item.get("content", [])
    ]


async def test_reposted_item_with_source_id_persists_once(
    client: httpx.AsyncClient,
) -> None:
    session_id = await _create_session(client, "idem-repost")
    first = await _post_item(client, session_id, text="hello once", source_id="rec-1:0:message")
    second = await _post_item(client, session_id, text="hello once", source_id="rec-1:0:message")
    third = await _post_item(client, session_id, text="hello once", source_id="rec-1:0:message")
    assert first["item_id"] == second["item_id"] == third["item_id"]
    assert await _message_texts(client, session_id) == ["hello once"]


async def test_distinct_source_ids_persist_separately(
    client: httpx.AsyncClient,
) -> None:
    session_id = await _create_session(client, "idem-distinct")
    await _post_item(client, session_id, text="same text", source_id="rec-1:0:message")
    await _post_item(client, session_id, text="same text", source_id="rec-2:0:message")
    assert await _message_texts(client, session_id) == ["same text", "same text"]


async def test_agy_reader_restart_preserves_messages_and_tool_pairs(
    client: httpx.AsyncClient,
) -> None:
    from omnigent.harnesses.antigravity_native.reader import _emit_step

    session_id = await _create_session(client, "agy-reader-restart")
    fixtures = Path(__file__).parents[2] / "fixtures" / "antigravity" / "steps"
    steps = [
        json.loads((fixtures / f"{name}.json").read_text())
        for name in ("user_input", "stream_view_file_done", "stream_planner_text_done")
    ]

    async def replay(snapshot, cascade_id="cascade-original"):
        turn_active = False
        for step in snapshot:
            turn_active = await _emit_step(
                step,
                client=client,
                session_id=session_id,
                cascade_id=cascade_id,
                turn_active=turn_active,
            )

    async def items():
        response = await client.get(f"/v1/sessions/{session_id}/items")
        response.raise_for_status()
        return response.json()["data"]

    await replay(steps)
    original = await items()
    assert [item["type"] for item in original] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert original[1]["call_id"] == original[2]["call_id"]

    # A restarted reader has no in-memory seen set and replays the snapshot.
    await replay(copy.deepcopy(steps))
    assert await items() == original

    # Repeating the same words in a later turn must still create a new item.
    followup = copy.deepcopy(steps[0])
    followup["metadata"]["executionId"] = "next-user-turn"
    await replay([*steps, followup])
    after_followup = await items()
    assert len(after_followup) == 5
    assert after_followup[-1]["content"] == original[0]["content"]

    # A different cascade is a different source even when step indices repeat.
    await replay(steps, cascade_id="cascade-after-clear")
    assert len(await items()) == 9


async def test_repost_without_source_id_keeps_legacy_behavior(
    client: httpx.AsyncClient,
) -> None:
    session_id = await _create_session(client, "idem-legacy")
    await _post_item(client, session_id, text="legacy", source_id=None)
    await _post_item(client, session_id, text="legacy", source_id=None)
    assert await _message_texts(client, session_id) == ["legacy", "legacy"]


async def test_reposted_batch_persists_each_item_once_in_order(
    client: httpx.AsyncClient,
) -> None:
    # A forwarder re-posts a timed-out batch whose prefix already committed; the
    # run's single append must dedupe item by item and keep the batch order.
    session_id = await _create_session(client, "idem-batch")
    batch = [
        {
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "assistant",
                    "content": [{"type": "input_text", "text": f"part {i}"}],
                    "agent": "worker",
                },
                "response_id": "resp_claude_echo",
                "source_id": f"rec-{i}:0:message",
            },
        }
        for i in range(5)
    ]
    first = await client.post(f"/v1/sessions/{session_id}/events", json=batch[:3])
    second = await client.post(f"/v1/sessions/{session_id}/events", json=batch)
    assert first.status_code in (200, 201, 202), first.text
    assert second.status_code in (200, 201, 202), second.text
    first_ids = [ack["item_id"] for ack in first.json()]
    second_ids = [ack["item_id"] for ack in second.json()]
    assert second_ids[:3] == first_ids
    assert len(set(second_ids)) == 5
    assert await _message_texts(client, session_id) == [f"part {i}" for i in range(5)]


async def test_duplicate_repost_restores_the_drained_pending_input(
    client: httpx.AsyncClient,
) -> None:
    """A duplicate must not consume the NEXT queued web message's entry.

    The persist path drains the oldest pending input before it knows the
    item is a duplicate; the dedupe result restores that entry to the
    front of the queue so the next genuine message still claims it.
    """
    session_id = await _create_session(client, "idem-pending")
    await _post_item(client, session_id, text="first msg", source_id="rec-1:0:message")

    next_pending = pending_inputs.record(
        session_id,
        [{"type": "input_text", "text": "second msg"}],
        created_by="alice@example.com",
    )
    # Duplicate of the already-persisted first message arrives late.
    await _post_item(client, session_id, text="first msg", source_id="rec-1:0:message")

    snapshot = pending_inputs.snapshot_for(session_id)
    assert [entry["pending_id"] for entry in snapshot] == [next_pending]
    assert await _message_texts(client, session_id) == ["first msg"]


async def test_bad_source_id_is_rejected(client: httpx.AsyncClient) -> None:
    session_id = await _create_session(client, "idem-bad")
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "x"}],
                },
                "response_id": "resp_claude_echo",
                "source_id": "x" * 300,
            },
        },
    )
    assert resp.status_code == 400


def test_client_cannot_smuggle_a_stable_id() -> None:
    """``stable_id`` is internal-only: a client key inside event data is
    dropped by the item builder, never bound onto the entity."""
    from omnigent.server.routes._sessions.helpers import _build_new_item
    from omnigent.server.schemas import SessionEventInput

    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "x"}],
            "stable_id": "ab" * 16,
        },
    )
    assert _build_new_item(body, "resp").stable_id is None


@pytest.mark.parametrize("flag", [True, False], ids=["on", "off"])
async def test_mirrored_item_replies_carry_the_live_image_flag(
    app: FastAPI, client: httpx.AsyncClient, flag: bool
) -> None:
    """A transcript forwarder hears ``claude_native_images`` flip on its next reply."""
    session_id = await _create_session(client, f"image-flag-{flag}")
    for value in (flag, not flag):
        app.state.feature_flags = FeatureFlags(
            frozenset({Feature.CLAUDE_NATIVE_IMAGES}) if value else frozenset()
        )
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"flag {value}"}],
                    },
                    "response_id": "resp_claude_echo",
                    "source_id": f"rec-flag-{value}:0:message",
                },
            },
        )
        assert resp.status_code in (200, 201, 202), resp.text
        assert resp.headers[CLAUDE_NATIVE_IMAGES_HEADER] == ("1" if value else "0")


@pytest.mark.parametrize(
    ("flag", "text", "recorded"),
    [
        (True, "[Image #1]", True),
        (False, "[Image #1]", False),
        # The mark skips only a user message of image labels, never other text.
        (False, "[Image #1] not only labels", True),
    ],
    ids=["on", "off", "off-with-text"],
)
async def test_an_image_alone_echo_is_recorded_only_while_the_flag_is_on(
    app: FastAPI, client: httpx.AsyncClient, flag: bool, text: str, recorded: bool
) -> None:
    """Off, a host's labels-only echo of an image alone is acknowledged and not recorded."""
    session_id = await _create_session(client, f"image-alone-{flag}-{recorded}")
    app.state.feature_flags = FeatureFlags(
        frozenset({Feature.CLAUDE_NATIVE_IMAGES}) if flag else frozenset()
    )
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
                "response_id": "resp_claude_echo",
                "source_id": "rec-image-alone:0:message",
                "native_image_count": 1,
                "native_images_only": True,
            },
        },
    )
    assert resp.status_code in (200, 201, 202), resp.text
    assert resp.headers[CLAUDE_NATIVE_IMAGES_HEADER] == ("1" if flag else "0")
    assert len(await _message_texts(client, session_id)) == (1 if recorded else 0)


# A 1x1 transparent PNG, small enough to keep its bytes and hash id unchanged on upload.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


async def test_an_image_alone_delivered_after_turn_off_settles_its_queued_message(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    """Uploaded on, delivered after off, then text: both settle, nothing reads as not received."""
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-native"}}
    )
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    app.state.feature_flags = FeatureFlags(frozenset({Feature.CLAUDE_NATIVE_IMAGES}))
    uploaded = await client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("image.png", _PNG, "image/png")},
    )
    assert uploaded.status_code == 201, uploaded.text
    image = {"type": "input_image", "file_id": uploaded.json()["id"], "filename": "image.png"}
    pending_inputs.reset_for_tests()
    try:
        pending_inputs.record(session_id, [image], created_by="sender@example.test")
        pending_inputs.record(
            session_id,
            [{"type": "input_text", "text": "and now this"}],
            created_by="sender@example.test",
        )
        app.state.feature_flags = FeatureFlags(frozenset())
        # The host's echoes: the image alone as its label and count, unmarked because a
        # queued chat image was pasted, then the text.
        for source_id, content, extra in (
            ("rec-image:0:message", "[Image #1]", {"native_image_count": 1}),
            ("rec-text:0:message", "and now this", {}),
        ):
            resp = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "external_conversation_item",
                    "data": {
                        "item_type": "message",
                        "item_data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": content}],
                        },
                        "response_id": "resp_claude_echo",
                        "source_id": source_id,
                        **extra,
                    },
                },
            )
            assert resp.status_code in (200, 201, 202), resp.text
        listed = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        # No "error" item reports the image as not received.
        items = [item for item in listed if item["type"] in ("message", "error")]
        assert [item["type"] for item in items] == ["message", "message"]
        assert items[0]["content"] == [image]
        assert items[1]["content"] == [{"type": "input_text", "text": "and now this"}]
        assert pending_inputs.snapshot_for(session_id) == []
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.parametrize(
    ("queued_images", "shape", "uploaded_while_on", "recorded", "file_reads"),
    [
        (1, "image", True, True, 1),
        (0, "image", True, False, 0),
        (2, "image", True, False, 0),
        (1, "image", False, False, 1),
        (1, "image-and-document", True, False, 0),
        (1, "same-image-twice", True, True, 1),
        (1, "after-an-inline-image", True, False, 0),
    ],
    ids=[
        "one-queued",
        "none-queued",
        "two-queued",
        "uploaded-while-off",
        "image-and-document",
        "same-image-twice",
        "after-an-inline-image",
    ],
)
async def test_a_marked_image_alone_echo_settles_only_a_unique_queued_message(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    queued_images: int,
    shape: str,
    uploaded_while_on: bool,
    recorded: bool,
    file_reads: int,
) -> None:
    """
    Off, a marked image-only echo from a host that couldn't tell it came from the chat is
    recorded only when exactly one queued image-only message matches it and its image was
    uploaded for native delivery, even when it is queued after the turn-off. With none it
    is a terminal paste and stays unrecorded, two are ambiguous, and an image uploaded while
    off reached Claude Code as a file path, so a terminal paste can't settle it. A message
    with a document isn't images alone, an image attached twice is read once, and an older
    inline image without a file id still counts, so the echo is ambiguous.
    """
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-native"}}
    )
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    app.state.feature_flags = FeatureFlags(
        frozenset({Feature.CLAUDE_NATIVE_IMAGES}) if uploaded_while_on else frozenset()
    )
    images = []
    for index in range(queued_images):
        uploaded = await client.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": (f"image{index}.png", _PNG + bytes([index]), "image/png")},
        )
        assert uploaded.status_code == 201, uploaded.text
        images.append(
            {"type": "input_image", "file_id": uploaded.json()["id"], "filename": "image.png"}
        )
    document = {"type": "input_file", "file_id": "queued-document", "filename": "notes.pdf"}
    queued = [
        {"image-and-document": [image, document], "same-image-twice": [image, image]}.get(
            shape, [image]
        )
        for image in images
    ]
    if shape == "after-an-inline-image":
        queued.insert(0, [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}])
    echoed = 2 if shape == "same-image-twice" else 1
    after_image_echo: list[list[dict[str, Any]]] = []
    pending_inputs.reset_for_tests()
    try:
        for content in queued:
            pending_inputs.record(session_id, content, created_by="sender@example.test")
        pending_inputs.record(
            session_id,
            [{"type": "input_text", "text": "and now this"}],
            created_by="sender@example.test",
        )
        app.state.feature_flags = FeatureFlags(frozenset())
        for source_id, content, extra in (
            (
                "rec-image:0:message",
                " ".join(f"[Image #{number}]" for number in range(1, echoed + 1)),
                {"native_image_count": echoed, "native_images_only": True},
            ),
            ("rec-text:0:message", "and now this", {}),
        ):
            with recorded_statements(db_uri) as statements:
                resp = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "external_conversation_item",
                        "data": {
                            "item_type": "message",
                            "item_data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": content}],
                            },
                            "response_id": "resp_claude_echo",
                            "source_id": source_id,
                            **extra,
                        },
                    },
                )
            assert resp.status_code in (200, 201, 202), resp.text
            if source_id.startswith("rec-image"):
                after_image_echo = [
                    entry["content"] for entry in pending_inputs.snapshot_for(session_id)
                ]
                # One primary-key read per distinct file of the one matching queued message.
                assert (
                    sum(bool(re.search(r"\bFROM files\b", sql)) for sql in statements)
                    == file_reads
                ), statements
        listed = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        messages = [item for item in listed if item["type"] == "message"]
        if recorded:
            assert [item["type"] for item in listed if item["type"] in ("message", "error")] == [
                "message",
                "message",
            ]
            assert messages[0]["content"] == queued[0]
            assert pending_inputs.snapshot_for(session_id) == []
        else:
            # The image-only echo stays unrecorded; only the text echo is stored.
            assert [item["content"] for item in messages][-1] == [
                {"type": "input_text", "text": "and now this"}
            ]
            assert not any(
                item["content"] == [{"type": "input_text", "text": "[Image #1]"}]
                for item in messages
            )
            # The image-only echo took no queued message.
            assert after_image_echo[: len(queued)] == queued
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.parametrize("echo", ["marked-labels", "labels", "image"])
async def test_an_image_alone_echo_never_takes_the_oldest_queued_input(
    app: FastAPI, client: httpx.AsyncClient, echo: str
) -> None:
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "claude-native"}}
    )
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    app.state.feature_flags = FeatureFlags(frozenset({Feature.CLAUDE_NATIVE_IMAGES}))
    if echo == "image":
        uploaded = await client.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": ("image.png", _PNG, "image/png")},
        )
        assert uploaded.status_code == 201, uploaded.text
        content: list[dict[str, Any]] = [
            {"type": "input_image", "file_id": uploaded.json()["id"], "filename": "image.png"}
        ]
        extra: dict[str, Any] = {}
    else:
        content = [{"type": "input_text", "text": "[Image #1]"}]
        extra = {"native_image_count": 1}
        if echo == "marked-labels":
            extra["native_images_only"] = True
    queued = [{"type": "input_text", "text": "still queued"}]
    pending_inputs.reset_for_tests()
    try:
        pending_inputs.record(session_id, queued, created_by="sender@example.test")
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": {"role": "user", "content": content},
                    "response_id": "resp_claude_echo",
                    "source_id": "rec-terminal-image:0:message",
                    **extra,
                },
            },
        )
        assert resp.status_code in (200, 201, 202), resp.text
        assert [entry["content"] for entry in pending_inputs.snapshot_for(session_id)] == [queued]
    finally:
        pending_inputs.reset_for_tests()
