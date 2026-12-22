"""Transport tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    ClaudeTranscriptItem,
    record_hook_event,
)
from omnigent.native.image_content import (
    CLAUDE_NATIVE_IMAGES_HEADER,
    record_native_images_delivered,
)
from omnigent.runner import journal_tools
from omnigent.runner.transports.ws_tunnel.event_delivery import (
    RunnerEventDispatcher,
    TunnelEventClient,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    EventAckFrame,
    EventBatchFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runtime.tool_output import cap_tool_output
from omnigent.session_event_batch import MAX_SESSION_EVENT_REQUEST_BYTES
from tests.harnesses.claude_native.forwarder._support import (
    _ForwarderClock,
    _get_recorded_request,
    _start_recording_server,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", [False, True])
async def test_handback_provenance_is_transported_outside_message_content(candidate: bool) -> None:
    captured: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(202)

    item = ClaudeTranscriptItem(
        source_id="native-handback",
        item_type="message",
        data={
            "role": "user",
            **({"is_meta": True} if not candidate else {}),
            "content": [{"type": "input_text", "text": "Done."}],
        },
        response_id="parent-turn",
        subagent_return_id=None if candidate else "native-agent-1",
        agent_message_candidate=candidate,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)
    assert captured[0]["data"].get("subagent_return_id") == (
        None if candidate else "native-agent-1"
    )
    assert captured[0]["data"].get("agent_message_candidate", False) == candidate
    assert captured[0]["data"]["item_data"] == item.data
    assert "subagent_return_id" not in captured[0]["data"]["item_data"]
    assert "agent_message_candidate" not in captured[0]["data"]["item_data"]
    assert forwarder._external_conversation_item_event(item) == captured[0]


def _server_info(flag: bool | None) -> httpx.Response:
    """``GET /v1/info`` with the flag on, off, or missing as on servers that predate it."""
    features = {} if flag is None else {"claude_native_images": flag}
    return httpx.Response(200, json={"features": features})


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_large_user_images_reference_existing_uploads(retry: bool) -> None:
    image_url = "data:image/png;base64," + base64.b64encode(b"image" * 300_000).decode("ascii")
    item = ClaudeTranscriptItem(
        source_id="image-prompt",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "compare these images"},
                *[{"type": "input_image", "image_url": image_url} for _ in range(6)],
            ],
        },
    )
    delivered: list[dict[str, Any]] = []
    attempts = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/v1/info":
            return _server_info(True)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})
        assert request.url.path.endswith("/events")
        assert len(request.content) < MAX_SESSION_EVENT_REQUEST_BYTES
        attempts += 1
        if retry and attempts == 1:
            raise httpx.ReadTimeout("reply lost", request=request)
        delivered.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        if retry:
            with pytest.raises(httpx.ReadTimeout):
                await forwarder._post_external_conversation_item(
                    client, session_id="parent", item=item
                )
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)

    content = delivered[0]["data"]["item_data"]["content"]
    assert content[0] == item.data["content"][0]
    assert (
        content[1:]
        == [{"type": "input_image", "file_id": "stored-image", "filename": "image.png"}] * 6
    )
    assert item.data["content"][1]["image_url"] == image_url
    assert attempts == (2 if retry else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("info", "unreadable"),
    [
        pytest.param(lambda: _server_info(False), False, id="off"),
        pytest.param(lambda: _server_info(None), False, id="older-server"),
        pytest.param(lambda: httpx.Response(503), True, id="unreadable"),
    ],
)
@pytest.mark.parametrize("text", ["[Image #1] describe this image", "[Image #1]"])
async def test_images_stay_out_of_the_mirror_while_the_flag_is_off(
    info: Callable[[], httpx.Response],
    unreadable: bool,
    text: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = ClaudeTranscriptItem(
        source_id="flag-off-image",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": text},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        },
    )
    delivered: list[dict[str, Any]] = []
    reads = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        if request.url.path == "/v1/info":
            reads += 1
            return info()
        assert request.url.path.endswith("/events"), f"unexpected {request.method} {request.url}"
        delivered.append(json.loads(request.content))
        return httpx.Response(202)

    clock = [1_000.0]
    monkeypatch.setattr(journal_tools.time, "monotonic", lambda: clock[0])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        for _ in range(3):
            await forwarder._post_external_conversation_item(
                client, session_id="parent", item=item
            )
            clock[0] += 120.0

    # An off answer stands until a reconnect; an unreadable one is read again a minute on.
    assert reads == (3 if unreadable else 1)
    assert [event["data"]["item_data"]["content"] for event in delivered] == [
        [{"type": "input_text", "text": text}]
    ] * 3
    assert [event["data"]["native_image_count"] for event in delivered] == [1] * 3


@pytest.mark.asyncio
async def test_turning_the_flag_off_stops_the_mirror_after_a_reconnect() -> None:
    """An on answer stands until a reconnect, which reads the flag again for the next image."""
    item = ClaudeTranscriptItem(
        source_id="flag-turned-off",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[Image #1] describe"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        },
    )
    flag = True
    requests: list[tuple[str, str]] = []
    delivered: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(flag)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})
        delivered.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)
        flag = False
        journal_tools.invalidate_server_features(client)
        requests.clear()
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)

    assert requests == [("GET", "/v1/info"), ("POST", "/v1/sessions/parent/events")]
    assert [event["data"]["item_data"]["content"] for event in delivered] == [
        [
            {"type": "input_text", "text": "describe"},
            {"type": "input_image", "file_id": "stored-image", "filename": "image.png"},
        ],
        [{"type": "input_text", "text": "[Image #1] describe"}],
    ]


@pytest.mark.asyncio
async def test_a_reply_stamped_off_stops_the_mirror_at_the_next_image_without_a_read() -> None:
    """The server stamps its flag on each mirrored item's reply, so a flip needs no read."""
    item = ClaudeTranscriptItem(
        source_id="flag-stamped-off",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[Image #1] describe"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        },
    )
    stamp = "1"
    requests: list[tuple[str, str]] = []
    delivered: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(True)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})
        delivered.append(json.loads(request.content))
        return httpx.Response(202, headers={CLAUDE_NATIVE_IMAGES_HEADER: stamp})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)
        stamp = "0"
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)
        requests.clear()
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)

    # The reply to the second message carried the off flip; the third reads nothing.
    assert requests == [("POST", "/v1/sessions/parent/events")]
    assert delivered[-1]["data"]["item_data"]["content"] == [
        {"type": "input_text", "text": "[Image #1] describe"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("server", ["stamping", "older"])
async def test_an_image_alone_under_a_cached_off_answer(server: str, tmp_path: Path) -> None:
    """
    Covers image-only echoes under a cached off answer, after a marker an earlier run left.
    A stamping server is sent their labels marked to skip while off; after a native paste it
    keeps its answer and is sent them unmarked, which the server records and settles against
    the queued message by image count (see test_session_resources'
    test_an_echo_that_left_its_images_out_matches_by_their_count). A client that has never
    had a stamped reply takes a native paste as on, and mirrors the image.
    """
    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    text = ClaudeTranscriptItem(
        source_id="text",
        item_type="message",
        response_id="turn",
        data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    )

    def image_alone(source_id: str) -> ClaudeTranscriptItem:
        return ClaudeTranscriptItem(
            source_id=source_id,
            item_type="message",
            response_id="turn",
            data={"role": "user", "content": [image]},
        )

    requests: list[tuple[str, str]] = []
    delivered: list[dict[str, Any]] = []
    # A marker an earlier run left must not read as a paste for this client.
    record_native_images_delivered(tmp_path)

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(False)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})
        delivered.append(json.loads(request.content))
        headers = {CLAUDE_NATIVE_IMAGES_HEADER: "0"} if server == "stamping" else {}
        return httpx.Response(202, headers=headers)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        post = forwarder._post_external_conversation_item
        await post(client, session_id="parent", item=text, bridge_dir=tmp_path)
        requests.clear()
        await post(client, session_id="parent", item=image_alone("first"), bridge_dir=tmp_path)
        events = "/v1/sessions/parent/events"
        if server == "stamping":
            assert requests == [("GET", "/v1/info"), ("POST", events)]
            assert delivered[-1]["data"]["native_images_only"] is True
            assert delivered[-1]["data"]["item_data"]["content"] == [
                {"type": "input_text", "text": "[Image #1]"}
            ]
        else:
            assert requests == [("GET", "/v1/info")]
        # A chat image the server recorded for native delivery is pasted.
        record_native_images_delivered(tmp_path)
        requests.clear()
        await post(client, session_id="parent", item=image_alone("second"), bridge_dir=tmp_path)

    assert ("GET", "/v1/info") not in requests
    if server == "stamping":
        # The stamped off answer stands, so no image request; the paste shows a queued chat
        # message is waiting, so its labels go unmarked for the server to settle by count.
        assert requests == [("POST", "/v1/sessions/parent/events")]
        assert delivered[-1]["data"]["item_data"]["content"] == [
            {"type": "input_text", "text": "[Image #1]"}
        ]
        assert delivered[-1]["data"]["native_image_count"] == 1
        assert "native_images_only" not in delivered[-1]["data"]
    else:
        assert delivered[-1]["data"]["item_data"]["content"] == [
            {"type": "input_image", "file_id": "stored-image", "filename": "image.png"}
        ]


@pytest.mark.asyncio
async def test_an_unstamped_reply_turns_a_cached_on_answer_off() -> None:
    """After a rollback, an older server's reply stops the image requests it can't answer."""
    image = ClaudeTranscriptItem(
        source_id="image",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[Image #1] describe"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        },
    )
    text = ClaudeTranscriptItem(
        source_id="text",
        item_type="message",
        response_id="turn",
        data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    )
    stamps = iter([{CLAUDE_NATIVE_IMAGES_HEADER: "1"}, {}, {}])
    requests: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(True)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})
        return httpx.Response(202, headers=next(stamps))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=image)
        await forwarder._post_external_conversation_item(client, session_id="parent", item=text)
        requests.clear()
        await forwarder._post_external_conversation_item(client, session_id="parent", item=image)

    assert requests == [("POST", "/v1/sessions/parent/events")]


@pytest.mark.asyncio
async def test_an_unstamped_reply_stops_image_only_echoes_until_a_stamp_returns(
    tmp_path: Path,
) -> None:
    """After a rollback or a reply from an older replica, no image-only echo goes out."""
    text = ClaudeTranscriptItem(
        source_id="text",
        item_type="message",
        response_id="turn",
        data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    )
    image_alone = ClaudeTranscriptItem(
        source_id="image",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}],
        },
    )
    stamps = iter([{CLAUDE_NATIVE_IMAGES_HEADER: "0"}, {}])
    requests: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(False)
        return httpx.Response(202, headers=next(stamps))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        post = forwarder._post_external_conversation_item
        # A stamped reply, then an unstamped one from an older server.
        await post(client, session_id="parent", item=text, bridge_dir=tmp_path)
        await post(client, session_id="parent", item=text, bridge_dir=tmp_path)
        requests.clear()
        await post(client, session_id="parent", item=image_alone, bridge_dir=tmp_path)

    assert requests == [("GET", "/v1/info")]


def _image_message(source_id: str, *, text: str | None = "describe") -> ClaudeTranscriptItem:
    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    return ClaudeTranscriptItem(
        source_id=source_id,
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": f"[Image #1] {text}"}, image]
            if text is not None
            else [image],
        },
    )


@pytest.mark.asyncio
async def test_a_tunnel_ack_stamped_off_stops_the_mirror_at_the_next_image(
    tmp_path: Path,
) -> None:
    """On the runner tunnel, the ack carries the flag the HTTP reply would, so off lands."""
    dispatcher = RunnerEventDispatcher()
    flag = {"on": True}

    async def send(text: str) -> None:
        frame = decode_frame(text)
        assert isinstance(frame, EventBatchFrame)
        ack = EventAckFrame(frame.id, len(frame.events), claude_native_images=flag["on"])
        dispatcher.acknowledge(decode_frame(encode_frame(ack)))

    dispatcher.ready(send)
    http: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        http.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(True)
        return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})

    async with TunnelEventClient(
        event_dispatcher=dispatcher,
        transport=httpx.MockTransport(handle),
        base_url="http://example.test",
    ) as client:
        post = forwarder._post_external_conversation_item
        await post(client, session_id="parent", item=_image_message("on"), bridge_dir=tmp_path)
        assert http[0] == ("GET", "/v1/info")
        assert http[1][1].startswith("/v1/sessions/parent/resources/files/")
        flag["on"] = False
        text = ClaudeTranscriptItem(
            source_id="reply",
            item_type="message",
            response_id="turn",
            data={"role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
        )
        await post(client, session_id="parent", item=text, bridge_dir=tmp_path)
        http.clear()
        await post(client, session_id="parent", item=_image_message("off"), bridge_dir=tmp_path)

    assert http == []


@pytest.mark.asyncio
async def test_an_image_delivered_after_an_off_stamp_starts_no_image_requests(
    tmp_path: Path,
) -> None:
    """
    An image uploaded while on but delivered after an off reply keeps that off answer:
    its echo goes with its labels and image count, which the server matches to the
    queued message's own uploads, and no image lookup or upload starts.
    """
    requests: list[tuple[str, str]] = []
    delivered: list[dict[str, Any]] = []
    stamp = {"value": "1"}

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/v1/info":
            return _server_info(True)
        if request.method == "GET":
            return httpx.Response(200, json={"id": "stored-image", "name": "image.png"})
        delivered.append(json.loads(request.content))
        return httpx.Response(202, headers={CLAUDE_NATIVE_IMAGES_HEADER: stamp["value"]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        post = forwarder._post_external_conversation_item
        await post(client, session_id="parent", item=_image_message("on"), bridge_dir=tmp_path)
        # The flag turns off and the reply says so; a queued chat image recorded for native
        # delivery while on is then pasted, writing a fresh token, and echoed.
        stamp["value"] = "0"
        await post(client, session_id="parent", item=_image_message("reply"), bridge_dir=tmp_path)
        record_native_images_delivered(tmp_path)
        requests.clear()
        await post(client, session_id="parent", item=_image_message("late"), bridge_dir=tmp_path)

    assert requests == [("POST", "/v1/sessions/parent/events")]
    assert delivered[-1]["data"]["item_data"]["content"] == [
        {"type": "input_text", "text": "[Image #1] describe"}
    ]
    assert delivered[-1]["data"]["native_image_count"] == 1


@pytest.mark.asyncio
async def test_a_retried_image_alone_keeps_its_native_paste_decision(tmp_path: Path) -> None:
    """A retry after a failed post reuses the first attempt's paste decision, so the echo of
    a queued chat image still goes unmarked for the server to settle."""
    image_alone = ClaudeTranscriptItem(
        source_id="queued-image",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}],
        },
    )
    text = ClaudeTranscriptItem(
        source_id="text",
        item_type="message",
        response_id="turn",
        data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    )
    delivered: list[dict[str, Any]] = []
    fail_next = {"value": False}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return _server_info(False)
        assert request.method == "POST" and request.url.path.endswith("/events")
        if fail_next["value"]:
            fail_next["value"] = False
            return httpx.Response(503)
        delivered.append(json.loads(request.content))
        return httpx.Response(202, headers={CLAUDE_NATIVE_IMAGES_HEADER: "0"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        post = forwarder._post_external_conversation_item
        # A stamped off answer and a first image message set the paste baseline.
        await post(client, session_id="parent", item=text, bridge_dir=tmp_path)
        await post(client, session_id="parent", item=_image_message("first"), bridge_dir=tmp_path)
        record_native_images_delivered(tmp_path)
        fail_next["value"] = True
        with pytest.raises(httpx.HTTPStatusError):
            await post(client, session_id="parent", item=image_alone, bridge_dir=tmp_path)
        await post(client, session_id="parent", item=image_alone, bridge_dir=tmp_path)

    assert delivered[-1]["data"]["source_id"] == "queued-image"
    assert "native_images_only" not in delivered[-1]["data"]
    assert delivered[-1]["data"]["native_image_count"] == 1


def _two_image_item() -> ClaudeTranscriptItem:
    return ClaudeTranscriptItem(
        source_id="two-images",
        item_type="message",
        response_id="turn",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[Image #1] [Image #2] describe these images"},
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64," + base64.b64encode(b"first").decode(),
                },
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64," + base64.b64encode(b"second").decode(),
                },
            ],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [413, 415])
async def test_refused_image_upload_keeps_the_rest_of_the_message(refusal: int) -> None:
    item = _two_image_item()
    delivered: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return _server_info(True)
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path.endswith("/resources/files"):
            if b"first" in request.read():
                return httpx.Response(refusal)
            return httpx.Response(201, json={"id": "second-upload", "name": "image.png"})
        delivered.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)

    assert len(delivered) == 1
    assert delivered[0]["data"]["item_data"]["content"] == [
        {"type": "input_text", "text": "describe these images"},
        {"type": "input_image", "file_id": "second-upload", "filename": "image.png"},
    ]
    assert delivered[0]["data"]["native_image_count"] == 2


# Claude Code records an image pasted without text as the image alone; a label stands in for it.
@pytest.mark.asyncio
@pytest.mark.parametrize("labelled", [False, True], ids=["image-alone", "with-its-label"])
@pytest.mark.parametrize("flag", [None, True], ids=["older-server", "refused"])
async def test_a_message_of_left_out_images_posts_their_labels(
    flag: bool | None, labelled: bool
) -> None:
    label = {"type": "input_text", "text": "[Image #1]"}
    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    item = ClaudeTranscriptItem(
        source_id="image-only",
        item_type="message",
        response_id="turn",
        data={"role": "user", "content": [label, image] if labelled else [image]},
    )
    delivered: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/info":
            return _server_info(flag)
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path.endswith("/resources/files"):
            return httpx.Response(413)
        delivered.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://example.test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)

    if flag is None and not labelled:
        # Off, a message of images alone isn't mirrored, as before images were read.
        assert delivered == []
        return
    assert [event["data"]["item_data"]["content"] for event in delivered] == [[label]]
    assert delivered[0]["data"]["native_image_count"] == 1


# A 403 gives up after three attempts; a 503 once it has failed for the retry budget.
@pytest.mark.asyncio
@pytest.mark.parametrize(("upload_status", "image_attempts"), [(403, 3), (503, 1)])
@pytest.mark.parametrize(
    "typed", ["[Image #1] [Image #2] describe these images", ""], ids=["text", "images-only"]
)
async def test_image_requests_that_keep_failing_leave_the_images_out(
    tmp_path: Path, upload_status: int, image_attempts: int, typed: str
) -> None:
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
    text = [{"type": "text", "text": typed}] if typed else []
    record = {
        "type": "user",
        "uuid": "two-images",
        "message": {"role": "user", "content": [*text, *images]},
    }
    transcript = json.dumps(record) + "\n"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(transcript, encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    uploads = 0
    delivered: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/v1/info":
            return _server_info(True)
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path.endswith("/resources/files"):
            uploads += 1
            return httpx.Response(upload_status)
        delivered.append(json.loads(request.content))
        return httpx.Response(202, json={})

    forwarder._reset_forward_health()
    tracker = forwarder._PostRetryTracker(
        base_delay_s=0.0, max_delay_s=0.0, transient_budget_s=0.0
    )
    dedupe = forwarder._ForwardDedupeState()
    state = forwarder.TranscriptForwardState(
        transcript_path=transcript_path, line_cursor=0, byte_offset=0
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        for _ in range(image_attempts + 1):
            # No part of the message is posted while its image requests are retried.
            assert delivered == []
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=tracker,
                dedupe=dedupe,
            )
    forwarder._reset_forward_health()

    assert uploads == image_attempts
    assert [event["data"]["item_data"]["content"] for event in delivered] == [
        [{"type": "input_text", "text": typed or "[Image #1] [Image #2]"}]
    ]
    assert delivered[0]["data"]["native_image_count"] == 2
    # Marked as the off path marks it, so a server whose flag turned off since skips it.
    assert delivered[0]["data"].get("native_images_only", False) is not bool(typed)
    assert state.byte_offset == len(transcript.encode("utf-8"))
    assert not (bridge_dir / "dead_letter.jsonl").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("character,encoded_bytes", [("x", 1), ("\x00", 6), ("€", 3)])
async def test_forwarder_caps_tool_output_before_request_body_limit(
    tmp_path: Path, character: str, encoded_bytes: int
) -> None:
    """Oversized tool results reach the server without blocking later transcript items."""
    output = character * (MAX_SESSION_EVENT_REQUEST_BYTES // encoded_bytes + 1)
    records = [
        {
            "type": "user",
            "uuid": "tool-result",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "call-1", "content": output}],
            },
        },
        {
            "type": "assistant",
            "uuid": "after-tool",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        },
    ]
    transcript = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(transcript, encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    delivered: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        # An early body rejection may close the upload before its HTTP error arrives.
        if len(request.content) > MAX_SESSION_EVENT_REQUEST_BYTES:
            raise httpx.ReadError("request body rejected", request=request)
        delivered.append(json.loads(request.content))
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        state = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=forwarder.TranscriptForwardState(
                transcript_path=transcript_path, line_cursor=0, byte_offset=0
            ),
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=forwarder._ForwardDedupeState(),
        )

    assert [event["data"]["source_id"] for event in delivered] == [
        "tool-result:0:function_call_output",
        "after-tool:0:message",
    ]
    assert delivered[0]["data"]["item_data"] == {
        "call_id": "call-1",
        "output": cap_tool_output(output),
    }
    assert "output truncated by omnigent" in delivered[0]["data"]["item_data"]["output"]
    assert delivered[1]["data"]["item_data"]["content"] == [
        {"type": "output_text", "text": "done"}
    ]
    assert state.byte_offset == len(transcript.encode("utf-8"))
    assert forwarder._read_forward_state(bridge_dir) == state
    assert not (bridge_dir / "dead_letter.jsonl").exists()
    assert transcript_path.read_text(encoding="utf-8") == transcript


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["small", None, {"content": "structured"}])
async def test_tool_output_upload_preserves_uncapped_data(output: object) -> None:
    """Small output and malformed non-string values retain their existing wire shape."""
    data = {"call_id": "call-1", "output": output}
    item = ClaudeTranscriptItem(
        source_id="tool-result",
        item_type="function_call_output",
        data=data,
        response_id="turn-1",
        subagent_return_id="child-1",
    )
    captured: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(202)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        await forwarder._post_external_conversation_item(client, session_id="parent", item=item)
    assert captured == [forwarder._external_conversation_item_event(item)]
    assert item.data is data
    assert item.data["output"] == output


class _CountingAuth(httpx.Auth):
    """
    Test httpx Auth that mints a unique bearer per request.

    Stamps ``Bearer token-<n>`` into ``Authorization`` where ``n`` is
    the one-based call count. The counter is the observable that
    proves the forwarder invokes the auth flow per outbound request
    instead of capturing a single Authorization header at client
    construction.
    """

    def __init__(self) -> None:
        """
        Initialize the auth with a zero call counter.

        :returns: None.
        """
        self.calls = 0

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        """
        Stamp a fresh ``Bearer token-<n>`` on every outgoing request.

        :param request: Outgoing httpx request.
        :yields: The request with a freshly minted ``Authorization``
            header.
        """
        self.calls += 1
        request.headers["Authorization"] = f"Bearer token-{self.calls}"
        yield request


@pytest.mark.asyncio
async def test_forwarder_uses_auth_to_refresh_token_per_request(tmp_path: Path) -> None:
    """
    Each outbound HTTP request carries a freshly minted bearer token.

    Regression test for the production bug where the forwarder
    captured the bearer at startup and never refreshed it. After the
    ~1h Databricks OAuth token TTL, the stale token caused the
    forwarder to spin in a permanent retry loop while the runner
    kept processing turns — results never reached the UI. The fix
    threads an ``httpx.Auth`` through the forwarder so the
    Authorization header is recomputed on every request.

    This test fails if the forwarder reverts to passing the bearer
    as a static header on the ``AsyncClient`` (httpx snapshots
    construction-time headers into ``client.headers`` and later
    dict mutation does not propagate to in-flight requests).
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    # Two assistant transcript items → two external_conversation_item
    # POSTs, which is all this test needs: distinct bearers on two
    # outbound requests. We use transcript items rather than hook status
    # because running/idle are no longer hook-derived (only
    # StopFailure→failed remains, a single edge).
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "first"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a2",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "second"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # SessionStart sets transcript_path so the forwarder reads the
    # transcript above; it posts no status of its own.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    auth = _CountingAuth()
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
            auth=auth,
        )
    )
    try:
        # Two external_conversation_item POSTs (one per assistant item).
        # The PATCH that mirrors the Claude session id is filtered out
        # by ``_get_recorded_request``'s default ``method="POST"``.
        first = await _get_recorded_request(server)
        second = await _get_recorded_request(server)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # Each POST carried a non-empty bearer minted by the auth flow
    # (matches ``Bearer token-<n>`` for some ``n``). The pattern check
    # would fail with ``None`` if auth were not threaded into the
    # AsyncClient at all.
    assert first["authorization"] is not None and first["authorization"].startswith(
        "Bearer token-"
    ), (
        f"First POST must carry a bearer minted by the counting auth, "
        f"got {first['authorization']!r}. ``None`` means auth was not "
        f"threaded into httpx.AsyncClient."
    )
    assert second["authorization"] is not None and second["authorization"].startswith(
        "Bearer token-"
    ), (
        f"Second POST must carry a bearer minted by the counting auth, "
        f"got {second['authorization']!r}."
    )
    # The load-bearing assertion: the two POSTs carry DIFFERENT
    # bearers. If they were equal, httpx would be reusing a
    # construction-time header snapshot instead of consulting the
    # auth flow per request — that is exactly the production bug.
    assert first["authorization"] != second["authorization"], (
        f"Two consecutive POSTs share the same Authorization "
        f"({first['authorization']!r}). The AsyncClient is reusing a "
        f"snapshot of the original header instead of consulting auth "
        f"on each request — this is the production token-refresh bug."
    )
    # Auth.auth_flow ran at least twice (one per recorded POST).
    # The mirroring PATCH may add one more invocation; the lower
    # bound is what matters — anything less means a request bypassed
    # the auth path entirely.
    assert auth.calls >= 2, (
        f"Expected the counting auth to fire at least twice (one per item POST), got {auth.calls}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "response_body", "rejection_reason"),
    [
        (
            422,
            {"detail": "event batch exceeds count or size limit"},
            "event batch exceeds count or size limit",
        ),
        (400, {"detail": "invalid_input"}, "invalid_input"),
        (422, {"detail": [{"input": "private transcript content"}]}, None),
        (422, {"detail": "private transcript content"}, None),
    ],
)
async def test_forwarder_drops_poison_item_after_bounded_permanent_retries(
    tmp_path: Path,
    status_code: int,
    response_body: dict[str, Any],
    rejection_reason: str | None,
) -> None:
    """
    Permanent item rejections eventually advance the transcript cursor.

    A malformed transcript item that Omnigent rejects with a permanent 4xx
    should not be reposted forever at the poll interval. After the
    retry budget is exhausted, the forwarder emits a failed status,
    marks the source id handled, persists the new byte cursor, and
    dead-letters the dropped item to disk so it is recoverable (#1120).
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "poison-item",
                "message": {"role": "assistant", "content": "bad item"},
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
    retry_tracker = forwarder._PostRetryTracker(
        max_permanent_attempts=2,
        base_delay_s=0.0,
        max_delay_s=0.0,
    )
    requests: list[dict[str, Any]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        """
        Reject conversation items but accept failure status posts.

        :param request: Outbound HTTP request from the forwarder.
        :returns: HTTP response for the mock Omnigent endpoint.
        """
        payload = json.loads(request.content.decode("utf-8"))
        assert isinstance(payload, dict)
        requests.append(payload)
        if payload["type"] == "external_conversation_item":
            return httpx.Response(status_code, json=response_body)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handle_request)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        dedupe = forwarder._ForwardDedupeState()
        first = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=retry_tracker,
            dedupe=dedupe,
        )
        second = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=first,
            retry_tracker=retry_tracker,
            dedupe=dedupe,
        )

    persisted = json.loads((bridge_dir / "transcript_forwarder.json").read_text("utf-8"))
    # The poison item is attempted twice, then the forwarder-failed status. No
    # status POST leads: the transcript path publishes none (Claude's status
    # file owns the badge).
    assert [request["type"] for request in requests] == [
        "external_conversation_item",
        "external_conversation_item",
        "external_session_status",
    ]
    # The failed edge carries BOTH the drop reason as ``output`` (#1113 — the
    # server surfaces it as the failure detail) and the turn's response id so
    # it closes the streaming turn instead of leaving its tool cards spinning.
    context = requests[-1]["data"].pop("failure_context")
    assert context["failure_source"] == "forwarder_delivery"
    assert context["detail_source"] == "forwarder_delivery_error"
    assert context["http_status"] == status_code
    assert context.get("forwarder_rejection_reason") == rejection_reason
    attributes = forwarder.failure_log_attributes(context)
    assert attributes["http_status"] == str(status_code)
    assert attributes.get("forwarder_rejection_reason") == rejection_reason
    assert "private transcript content" not in json.dumps(attributes)
    assert context["failure_id"]
    assert "poison-item:0:message" in context["forwarder_source_id"]
    assert requests[-1]["data"] == {
        "status": "failed",
        "output": "transcript item poison-item:0:message rejected",
        "response_id": requests[0]["data"]["response_id"],
    }
    assert first.byte_offset == 0
    assert second.byte_offset == transcript_path.stat().st_size
    assert second.line_cursor == 1
    assert second.seen_source_ids == ("poison-item:0:message",)
    assert persisted["byte_offset"] == transcript_path.stat().st_size
    assert persisted["seen_source_ids"] == ["poison-item:0:message"]
    # The dropped item is dead-lettered to disk so it is recoverable
    # instead of silently lost (#1120).
    dead_letter = (bridge_dir / "dead_letter.jsonl").read_text("utf-8").splitlines()
    assert len(dead_letter) == 1
    record = json.loads(dead_letter[0])
    assert record["session_id"] == "conv_abc"
    assert record["event_type"] == "external_conversation_item"
    assert record["reason"] == "permanent HTTP failure after retries"
    assert record["payload"]["item_type"] == "message"


@pytest.mark.parametrize(
    ("failure", "ambiguous"),
    [("read_timeout", True), ("connect_error", False), ("http_500", False)],
)
async def test_a_transient_give_up_says_whether_the_server_may_have_the_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, ambiguous: bool
) -> None:
    """An item given up after its retry budget is dead-lettered as ambiguously delivered
    when the request may have reached the server, as after a read timeout, but not after
    an error status or a connection that never opened."""
    clock = _ForwarderClock()
    monkeypatch.setattr(forwarder, "time", clock)
    forwarder._reset_forward_health()
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "stuck-item",
                "message": {"role": "assistant", "content": "stuck item"},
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
    retry_tracker = forwarder._PostRetryTracker(
        base_delay_s=0.0, max_delay_s=0.0, transient_budget_s=0.5
    )

    def _handle_request(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload["type"] != "external_conversation_item":
            return httpx.Response(202, json={})
        if failure == "read_timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if failure == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(500, json={"detail": "Internal Server Error"})

    transport = httpx.MockTransport(_handle_request)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        dedupe = forwarder._ForwardDedupeState()
        for _ in range(2):
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=retry_tracker,
                dedupe=dedupe,
            )
            # Other posts get through for the next second.
            retry_tracker.clear("other")
            clock.now += 1.0
            retry_tracker.clear("other")
            clock.now += 1.0
    forwarder._reset_forward_health()

    dead_letter = (bridge_dir / "dead_letter.jsonl").read_text("utf-8").splitlines()
    assert len(dead_letter) == 1
    record = json.loads(dead_letter[0])
    assert record["reason"] == "transient HTTP failure after retries"
    assert record["delivered_ambiguous"] is ambiguous


def _session_not_bound_rows(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    from omnigent.debug_logging import record_to_row

    return [
        record_to_row(record, source="runner")
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_forwarder_session_not_bound"
    ]


def _assistant_items_state(path: Path, *uuids: str) -> forwarder.TranscriptForwardState:
    """Write one assistant record per uuid; return a cursor positioned before them."""
    path.write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": uuid,
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": f"private reply {uuid}"}],
                    },
                }
            )
            for uuid in uuids
        )
        + "\n",
        encoding="utf-8",
    )
    return forwarder.TranscriptForwardState(
        transcript_path=path,
        line_cursor=0,
        byte_offset=0,
        cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(path, 0),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rejection_status", "dropped", "fails_session"),
    [
        pytest.param(403, True, False, id="session-left-this-runner"),
        pytest.param(422, True, True, id="rejected-item"),
        pytest.param(500, False, False, id="transient-server-error"),
    ],
)
async def test_failed_status_follows_why_an_item_was_not_delivered(
    tmp_path: Path, rejection_status: int, dropped: bool, fails_session: bool
) -> None:
    """
    Only a rejection of the item itself marks the session failed.

    After a host switch the superseded runner's forwarder keeps posting for a
    session now bound to another runner; the tunnel answers 403. The item is
    still dropped, but a failed status would flip the session that is live on
    its new runner. A 5xx is retried, never dropped.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    state = _assistant_items_state(transcript_path, "item-1")
    retry_tracker = forwarder._PostRetryTracker(
        max_permanent_attempts=1, base_delay_s=0.0, max_delay_s=0.0
    )
    requests: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["type"] == "external_conversation_item":
            return httpx.Response(rejection_status, json={"detail": "rejected"})
        return httpx.Response(202, json={})

    dedupe = forwarder._ForwardDedupeState()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        for _ in range(2):
            state = await forwarder._forward_available_items(
                client=client,
                session_id="conv_abc",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=retry_tracker,
                dedupe=dedupe,
            )

    statuses = [r["data"]["status"] for r in requests if r["type"] == "external_session_status"]
    assert statuses == (["failed"] if fails_session else [])
    assert (state.seen_source_ids == ("item-1:0:message",)) is dropped
    assert (state.byte_offset == transcript_path.stat().st_size) is dropped
    assert (bridge_dir / "dead_letter.jsonl").exists() is dropped


@pytest.mark.asyncio
async def test_session_left_runner_is_logged_once_without_item_content(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=forwarder.__name__)
    transcript_path = tmp_path / "session.jsonl"
    state = _assistant_items_state(transcript_path, "item-1", "item-2")

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "forbidden"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        state = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=tmp_path / "bridge",
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=forwarder._PostRetryTracker(
                max_permanent_attempts=1, base_delay_s=0.0, max_delay_s=0.0
            ),
            dedupe=forwarder._ForwardDedupeState(),
        )

    assert state.seen_source_ids == ("item-1:0:message", "item-2:0:message")
    [row] = _session_not_bound_rows(caplog)
    assert row["level"] == "INFO"
    assert row["session_id"] == "conv_abc"
    assert isinstance(row["attributes"], dict)
    assert row["attributes"]["source_id"] == "item-1:0:message"
    assert "private" not in json.dumps(row)


def test_session_not_bound_notice_repeats_only_for_a_new_session(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=forwarder.__name__)
    dedupe = forwarder._ForwardDedupeState()
    for session_id in ("conv_a", "conv_a", "conv_b"):
        forwarder._log_session_not_bound_once(
            dedupe, session_id=session_id, source_id="item-1:0:message"
        )
    assert [row["session_id"] for row in _session_not_bound_rows(caplog)] == ["conv_a", "conv_b"]


@pytest.mark.asyncio
async def test_rejected_hook_status_keeps_delivery_failure_identity(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "bridge"
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "Stop", "session_id": "native-session"},
    )
    requests: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(422 if payload["data"]["status"] == "idle" else 202)

    initial = forwarder.HookForwardState(event_cursor=0, byte_offset=0)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        for _ in range(2):
            # Replaying the same hook after a restart retains the delivery failure ID.
            state = initial
            retry_tracker = forwarder._PostRetryTracker(
                max_permanent_attempts=2, base_delay_s=0.0, max_delay_s=0.0
            )
            for attempt in range(2):
                state = await forwarder._forward_available_status_events(
                    client=client,
                    session_id="conv_synthetic",
                    bridge_dir=bridge_dir,
                    state=state,
                    retry_tracker=retry_tracker,
                    dedupe=forwarder._ForwardDedupeState(),
                    task_subjects={},
                    task_statuses={},
                    task_order=[],
                    response_id="resp_synthetic",
                )
                assert state.event_cursor == attempt
            assert state.byte_offset == (bridge_dir / "hooks.jsonl").stat().st_size

    assert [request["type"] for request in requests] == ["external_session_status"] * 6
    assert [request["data"]["status"] for request in requests] == ["idle", "idle", "failed"] * 2
    first, second = [
        request["data"] for request in requests if request["data"]["status"] == "failed"
    ]
    assert first == second
    assert first["response_id"] == "resp_synthetic"
    assert first["output"] == "hook status idle rejected"
    context = first["failure_context"]
    assert context["failure_source"] == "forwarder_delivery"
    assert context["detail_source"] == "forwarder_delivery_error"
    assert context["failure_decision"] == "session_failed"
    assert context["failure_id"]
    assert context["forwarder_source_id"] == f"hook:1:{state.byte_offset}:idle"
    assert "native_error_category" not in context
    persisted = json.loads((bridge_dir / "hook_forwarder.json").read_text("utf-8"))
    assert persisted["event_cursor"] == 1
    assert persisted["byte_offset"] == state.byte_offset


@pytest.mark.asyncio
async def test_undeliverable_subagent_result_drops_hook_status_without_failing(
    tmp_path: Path,
) -> None:
    bridge_dir = tmp_path / "bridge"
    record_hook_event(bridge_dir, {"hook_event_name": "Stop", "session_id": "native-session"})
    requests: list[dict[str, Any]] = []
    relayed_message = (
        "Runner rejected external_session_status 'idle' with status 503: "
        '{"error":"subagent_delivery_not_confirmed","reason":"missing_parent_inbox"}'
    )

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            503, json={"error": {"code": "runner_unavailable", "message": relayed_message}}
        )

    state = forwarder.HookForwardState(event_cursor=0, byte_offset=0)
    retry_tracker = forwarder._PostRetryTracker(
        max_not_confirmed_attempts=3, base_delay_s=0.0, max_delay_s=0.0
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as client:
        for _ in range(5):
            state = await forwarder._forward_available_status_events(
                client=client,
                session_id="conv_synthetic",
                bridge_dir=bridge_dir,
                state=state,
                retry_tracker=retry_tracker,
                dedupe=forwarder._ForwardDedupeState(),
                task_subjects={},
                task_statuses={},
                task_order=[],
                response_id="resp_synthetic",
            )

    assert [request["data"]["status"] for request in requests] == ["idle"] * 3
    assert state.event_cursor == 1


@pytest.mark.asyncio
async def test_forwarder_retries_user_item_on_ambiguous_post_failure(tmp_path: Path) -> None:
    """
    An ambiguous POST failure holds the cursor and re-posts the item.

    A user message typed while Claude is busy round-trips through the
    transcript and is POSTed as an ``external_conversation_item``. If
    that POST's response is lost (e.g. a read timeout on a flaky
    forwarder->server hop), the forwarder cannot know whether the server
    committed the item. Skipping it would silently lose the message from
    the conversation store whenever the server had NOT committed it —
    the web view then misses a message the terminal still shows. The
    POST carries a ``source_id`` idempotency key the server dedupes on,
    so re-posting a committed item is a no-op: the forwarder must retry.

    A failure here (the item marked handled after one ambiguous failure,
    never re-posted) is exactly the lost-user-message regression this
    guards against.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "user-msg-1",
                "message": {"role": "user", "content": "hello while busy"},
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
    retry_tracker = forwarder._PostRetryTracker(base_delay_s=0.0, max_delay_s=0.0)
    requests: list[dict[str, Any]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        """
        Fail the first item POST with a read timeout, then succeed.

        The timeout stands in for "request sent, response lost" — the
        ambiguous case where the server may or may not have committed
        the item.

        :param request: Outbound HTTP request from the forwarder.
        :returns: HTTP response for every POST after the first item POST.
        :raises httpx.ReadTimeout: For the first
            ``external_conversation_item`` POST, simulating a lost
            response.
        """
        payload = json.loads(request.content.decode("utf-8"))
        assert isinstance(payload, dict)
        requests.append(payload)
        first_item_post = payload["type"] == "external_conversation_item" and (
            sum(1 for r in requests if r["type"] == "external_conversation_item") == 1
        )
        if first_item_post:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handle_request)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        dedupe = forwarder._ForwardDedupeState()
        first = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=retry_tracker,
            dedupe=dedupe,
        )
        second = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=first,
            retry_tracker=retry_tracker,
            dedupe=dedupe,
        )

    item_posts = [r for r in requests if r["type"] == "external_conversation_item"]
    # Re-POSTed on the second poll (2 attempts): the ambiguous failure
    # must not mark the item handled — skipping it would lose the user
    # message from the conversation store when the server had not
    # committed it.
    assert len(item_posts) == 2
    # Every attempt carries the same server-side idempotency key, so the
    # retry is a no-op when the first POST WAS committed — no duplicate
    # user bubble.
    source_ids = {post["data"]["source_id"] for post in item_posts}
    assert source_ids == {"user-msg-1:0:message"}
    # No "failed" status: unlike a permanent 4xx rejection, a transient
    # failure is retried, so we must not flag the turn failed.
    assert all(r["type"] != "external_session_status" for r in requests)
    # First poll held the cursor (nothing handled); the successful retry
    # advanced it past the item and recorded it as handled.
    assert first.byte_offset == 0
    assert first.seen_source_ids == ()
    assert second.byte_offset == transcript_path.stat().st_size
    assert second.seen_source_ids == ("user-msg-1:0:message",)


@pytest.mark.asyncio
async def test_forwarder_retries_user_item_on_connect_error(tmp_path: Path) -> None:
    """
    A provably-undelivered POST failure is retried, not dropped.

    A connection-refused error proves the request never reached the
    server, so the item was not committed. Dropping it would silently
    lose a user message. The forwarder must hold the cursor and re-POST
    on the next poll.

    A failure here (item marked handled / cursor advanced after a
    connect error) would mean a user message is silently lost whenever
    the server is briefly unreachable.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "user-msg-2",
                "message": {"role": "user", "content": "server is down"},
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
    retry_tracker = forwarder._PostRetryTracker(base_delay_s=0.0, max_delay_s=0.0)
    requests: list[dict[str, Any]] = []

    def _handle_request(request: httpx.Request) -> httpx.Response:
        """
        Fail every item POST with a connection error (never delivered).

        :param request: Outbound HTTP request from the forwarder.
        :returns: HTTP response (never reached for the item POST).
        :raises httpx.ConnectError: For every ``external_conversation_item``
            POST, simulating an unreachable server.
        """
        payload = json.loads(request.content.decode("utf-8"))
        assert isinstance(payload, dict)
        requests.append(payload)
        if payload["type"] == "external_conversation_item":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(202, json={})

    transport = httpx.MockTransport(_handle_request)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        dedupe = forwarder._ForwardDedupeState()
        first = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=retry_tracker,
            dedupe=dedupe,
        )
        second = await forwarder._forward_available_items(
            client=client,
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            state=first,
            retry_tracker=retry_tracker,
            dedupe=dedupe,
        )

    item_posts = [r for r in requests if r["type"] == "external_conversation_item"]
    # Re-POSTed on the second poll (2 attempts): a connect error proves
    # non-delivery, so the item must be retried, not skipped.
    assert len(item_posts) == 2
    # Cursor held at the start and the item never marked handled, so it
    # keeps being retried until it lands.
    assert first.byte_offset == 0
    assert first.seen_source_ids == ()
    assert second.byte_offset == 0


def test_parse_json_response_returns_value_on_valid_json() -> None:
    """
    A normal JSON body parses through ``_parse_json_response`` unchanged.

    :returns: None.
    """
    resp = httpx.Response(200, json={"id": "conv_abc123"})
    assert forwarder._parse_json_response(resp, context="session snapshot") == {
        "id": "conv_abc123"
    }


def test_parse_json_response_raises_diagnosable_error_on_html_body() -> None:
    """
    An HTML body (e.g. an expired Databricks Apps OAuth login page served
    with a 200) raises a ``RuntimeError`` naming the content type and a
    body snippet, not an opaque ``json.JSONDecodeError``. The original
    parser error is preserved as ``__cause__`` for debugging.

    :returns: None.
    """
    resp = httpx.Response(
        200,
        html="<!DOCTYPE html><html><body>Sign in to continue</body></html>",
    )
    with pytest.raises(RuntimeError) as excinfo:
        forwarder._parse_json_response(resp, context="session 'conv_abc123' snapshot")
    message = str(excinfo.value)
    assert "session 'conv_abc123' snapshot" in message
    assert "text/html" in message
    assert "<!DOCTYPE html>" in message
    assert isinstance(excinfo.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_fetch_session_snapshot_raises_diagnosable_error_on_html_body() -> None:
    """
    ``_fetch_session_snapshot`` surfaces a clear error when the Sessions
    API returns a 200 HTML body instead of JSON — the failure mode behind
    Claude Code's "Unrecognized token '<'" crash when an auth/proxy page is
    served in place of the API response. Without the guard this raised a
    bare ``json.JSONDecodeError`` that the forwarder supervisor turned into
    a silent restart loop.

    :returns: None.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            html="<!DOCTYPE html><html><body>Sign in to continue</body></html>",
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        with pytest.raises(RuntimeError) as excinfo:
            await forwarder._fetch_session_snapshot(client, "conv_abc123")
    message = str(excinfo.value)
    assert "conv_abc123" in message
    assert "text/html" in message
