"""After the session stream reopens, the REPL renders the items it missed, once."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from omnigent_client import OmnigentClient
from omnigent_client._types import PaginatedList

from omnigent.repl import _repl as repl_mod
from omnigent.server.schemas import OutputItemDoneEvent, SessionInputConsumedEvent

_REPLY = {
    "id": "msg_reply",
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "the reply"}],
}


def _item_ids(events: list[object]) -> list[str | None]:
    return [repl_mod._stream_event_item_id(event) for event in events]


async def _run_pump(
    stream, list_items: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> list[object]:
    client = Mock(spec=OmnigentClient)
    client.sessions = SimpleNamespace(stream=stream, list_items=list_items)
    adapter = repl_mod._SessionsChatReplAdapter(client=client, agent_name="test-agent")
    adapter._session_id = "conv_1"
    monkeypatch.setattr(adapter, "_recover_runner_if_needed", AsyncMock())
    monkeypatch.setattr(adapter, "_bind_runner_if_needed", AsyncMock())
    real_sleep = asyncio.sleep
    monkeypatch.setattr(repl_mod.asyncio, "sleep", lambda _s: real_sleep(0))
    events: list[object] = []
    gaps: list[int] = []
    adapter._on_event = events.append
    adapter._on_stream_gap = lambda: gaps.append(len(events))
    task = asyncio.create_task(adapter._stream_pump())
    try:
        for _ in range(200):
            await real_sleep(0.01)
            if task.done():
                break
    finally:
        task.cancel()
    assert gaps in ([], [1]), "the gap hook runs once, before the caught-up items"
    return events


async def test_reopen_renders_missed_items_once_before_live_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens: list[asyncio.Event | None] = []

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        opens.append(opened)
        if len(opens) == 1:
            yield SessionInputConsumedEvent(
                type="session.input.consumed",
                data={"item_id": "msg_user", "type": "message", "data": {"role": "user"}},
            )
            raise httpx.RemoteProtocolError("peer closed connection")
        if len(opens) == 2:
            raise httpx.ConnectError("502 while reopening")
        assert opened is not None
        opened.set()
        # The reply was saved during the gap, so the live tail repeats it too.
        yield OutputItemDoneEvent(type="response.output_item.done", item=_REPLY)
        yield OutputItemDoneEvent(type="response.output_item.done", item={**_REPLY, "id": "x"})
        await asyncio.Event().wait()

    list_items = AsyncMock(return_value=PaginatedList(data=[_REPLY], has_more=False))
    events = await _run_pump(stream, list_items, monkeypatch)

    # One read, by the reopen that came up, from the last item the REPL saw.
    assert [call.kwargs["after"] for call in list_items.await_args_list] == ["msg_user"]
    assert _item_ids(events) == ["msg_user", "msg_reply", "x"]
    assert isinstance(events[1], OutputItemDoneEvent)


async def test_missed_user_message_is_replayed_as_input_consumed() -> None:
    item = {"id": "msg_u", "type": "message", "role": "user", "content": []}
    event = repl_mod._missed_item_event(item)
    assert isinstance(event, SessionInputConsumedEvent)
    assert event.data.item_id == "msg_u"
    assert event.data.data["role"] == "user"


async def test_first_open_does_not_read_items(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stream(session_id: str):
        yield OutputItemDoneEvent(type="response.output_item.done", item=_REPLY)
        await asyncio.Event().wait()

    list_items = AsyncMock()
    events = await _run_pump(stream, list_items, monkeypatch)
    list_items.assert_not_awaited()
    assert _item_ids(events) == ["msg_reply"]
