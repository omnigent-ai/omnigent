"""The reconnect catch-up scan inlines uploaded files, as a first history load does."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from omnigent.runner.app import _session_histories_ref, create_runner_app
from omnigent.runner.session_history import build_session_history
from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient

SESSION_ID = "conv_catch_up_files"
IMAGE_BLOCK = {"type": "input_image", "file_id": "file_example"}
DATA_URI = "data:image/png;base64,cG5n"


def _user(item_id: str, block: dict[str, Any]) -> dict[str, Any]:
    return {"id": item_id, "type": "message", "role": "user", "content": [dict(block)]}


def _reply(item_id: str) -> dict[str, Any]:
    """A trailing reply, so the scan has nothing to start a turn for."""
    content = [{"type": "output_text", "text": "seen"}]
    return {"id": item_id, "type": "message", "role": "assistant", "content": content}


def _server(
    items: list[dict[str, Any]],
    *,
    file_status: int = 200,
    on_file_read: Callable[[], None] | None = None,
) -> httpx.AsyncClient:
    def _handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/items"):
            return httpx.Response(200, json={"data": items, "has_more": False})
        if "/resources/files/" not in path:
            return httpx.Response(200, json={})
        if on_file_read is not None:
            on_file_read()
        if file_status != 200:
            return httpx.Response(file_status)
        if path.endswith("/content"):
            return httpx.Response(200, content=b"png")
        return httpx.Response(200, json={"content_type": "image/png"})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handle), base_url="http://server")


@pytest.fixture
def history() -> Iterator[list[dict[str, Any]]]:
    _session_histories_ref[SESSION_ID] = []
    yield _session_histories_ref[SESSION_ID]
    _session_histories_ref.pop(SESSION_ID, None)


async def _scan(server_client: httpx.AsyncClient) -> None:
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=server_client,
    )
    await app.state.catch_up_scan()


@pytest.mark.asyncio
async def test_catch_up_inlines_an_uploaded_image(history: list[dict[str, Any]]) -> None:
    await _scan(_server([_user("msg_1", IMAGE_BLOCK), _reply("msg_2")]))

    assert history[0]["content"] == [{"type": "input_image", "image_url": DATA_URI}]


@pytest.mark.asyncio
async def test_catch_up_leaves_text_unchanged(history: list[dict[str, Any]]) -> None:
    text = {"type": "input_text", "text": "hello"}

    await _scan(_server([_user("msg_1", text), _reply("msg_2")]))

    assert [item["content"] for item in history] == [[text], _reply("msg_2")["content"]]


@pytest.mark.asyncio
async def test_catch_up_keeps_the_block_when_the_fetch_fails(
    history: list[dict[str, Any]],
) -> None:
    await _scan(_server([_user("msg_1", IMAGE_BLOCK), _reply("msg_2")], file_status=404))

    assert history[0]["content"] == [IMAGE_BLOCK]
    assert [item["id"] for item in history] == ["msg_1", "msg_2"]


@pytest.mark.asyncio
async def test_items_added_during_the_fetch_stay_after_the_caught_up_ones(
    history: list[dict[str, Any]],
) -> None:
    later = _user("msg_later", {"type": "input_text", "text": "newer"})

    def _append_once() -> None:
        if later not in history:
            history.append(later)

    items = [_user("msg_1", IMAGE_BLOCK), _reply("msg_2")]
    await _scan(_server(items, on_file_read=_append_once))

    assert [item["id"] for item in history] == ["msg_1", "msg_2", "msg_later"]


@pytest.mark.asyncio
async def test_first_load_inlines_an_uploaded_image() -> None:
    session_history = build_session_history(
        _background_tasks=set(),
        _last_server_item_id={},
        _persist_cancellation_items=None,  # type: ignore[arg-type]
        _session_histories={},
        _session_spec_cache={},
        server_client=_server([_user("msg_1", IMAGE_BLOCK)]),
    )

    loaded = await session_history.load_history_as_input(SESSION_ID)

    assert loaded[0]["content"] == [{"type": "input_image", "image_url": DATA_URI}]
