"""After the session stream reopens, the REPL renders what it missed, once."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from omnigent_client import OmnigentClient
from omnigent_client._types import PaginatedList

from omnigent.repl import _repl as repl_mod
from omnigent.server.schemas import OutputItemDoneEvent, SessionInputConsumedEvent

_Stream = Callable[..., AsyncIterator[object]]
_real_sleep = asyncio.sleep


def _consumed(item_id: str, text: str) -> SessionInputConsumedEvent:
    return SessionInputConsumedEvent(
        type="session.input.consumed",
        data={
            "item_id": item_id,
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
        },
    )


def _done(item: dict[str, object]) -> OutputItemDoneEvent:
    return OutputItemDoneEvent(type="response.output_item.done", item=item)


def _reply(item_id: str, text: str = "the reply") -> dict[str, object]:
    return {
        "id": item_id,
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def _tool(item_id: str, item_type: str) -> dict[str, object]:
    return {"id": item_id, "type": item_type, "call_id": "call_1", "name": "t", "output": "ok"}


def _page(*items: dict[str, object]) -> PaginatedList:
    return PaginatedList(data=list(items), has_more=False)


def _shown(events: list[object]) -> list[str]:
    """What the renderer was handed, as ``<kind>:<id>``."""
    out = []
    for event in events:
        if isinstance(event, SessionInputConsumedEvent):
            out.append(f"input:{event.data.item_id}")
        elif isinstance(event, OutputItemDoneEvent):
            out.append(f"{event.item['type']}:{event.item['id']}")
    return out


async def _no_backoff(_seconds: float) -> None:
    await _real_sleep(0)


async def _pump(
    stream: _Stream,
    list_items: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    expect: int,
    at_start: bool = False,
) -> list[object]:
    """Run the adapter's stream pump until *expect* events reached the renderer."""
    client = Mock(spec=OmnigentClient)
    client.sessions = SimpleNamespace(stream=stream, list_items=list_items)
    adapter = repl_mod._SessionsChatReplAdapter(client=client, agent_name="test-agent")
    adapter._session_id = "conv_1"
    monkeypatch.setattr(adapter, "_recover_runner_if_needed", AsyncMock())
    monkeypatch.setattr(adapter, "_bind_runner_if_needed", AsyncMock())
    monkeypatch.setattr(repl_mod.asyncio, "sleep", _no_backoff)
    events: list[object] = []
    adapter._on_event = events.append
    adapter._on_stream_gap = lambda _missed: set()
    if at_start:
        adapter._gap.start_at(None)
    task = asyncio.create_task(adapter._stream_pump())
    try:
        async with asyncio.timeout(5):
            while len(_shown(events)) < expect and not task.done():
                await _real_sleep(0.01)
        # Anything rendered after the expected events would be a duplicate.
        await _real_sleep(0.05)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return events


async def test_reopen_renders_stored_items_the_stream_missed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens: list[asyncio.Event | None] = []

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        opens.append(opened)
        if len(opens) == 1:
            yield _consumed("msg_user", "hi")
            # Live tool events carry runner ids; the server stores them under its own.
            yield _done(_tool("fc_live", "function_call"))
            yield _done(_tool("fco_live", "function_call_output"))
            raise httpx.RemoteProtocolError("peer closed connection")
        if len(opens) == 2:
            raise httpx.ConnectError("502 while reopening")
        assert opened is not None
        opened.set()
        # Saved during the gap, so the live tail may repeat it, under the runner's id.
        yield _done(_reply("msg_live"))
        yield _done(_reply("msg_next", "next"))
        await asyncio.Event().wait()

    list_items = AsyncMock(
        return_value=_page(
            _tool("fc_stored", "function_call"),
            _tool("fco_stored", "function_call_output"),
            _reply("msg_stored"),
        )
    )
    events = await _pump(stream, list_items, monkeypatch, expect=5, at_start=True)

    assert opens[0] is None, "the first open reads nothing"
    # One read, by the reopen that came up, after the newest stored item shown.
    assert [c.kwargs["after"] for c in list_items.await_args_list] == ["msg_user"]
    assert _shown(events) == [
        "input:msg_user",
        "function_call:fc_live",
        "function_call_output:fco_live",
        "message:msg_stored",
        "message:msg_next",
    ]


async def test_failed_read_retries_from_the_same_item_despite_live_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opened is not None:
            opened.set()
        if opens == 1:
            yield _consumed("msg_a", "a")
            raise httpx.ReadError("dropped")
        if opens == 2:
            await _real_sleep(0.05)  # let the read fail first
            # Another client's message arrives live before the gap is recovered.
            yield _consumed("msg_c", "c")
            raise httpx.ReadError("dropped again")
        await asyncio.Event().wait()
        yield  # pragma: no cover

    list_items = AsyncMock(side_effect=[httpx.ConnectError("503"), _page(_reply("msg_b"))])
    events = await _pump(stream, list_items, monkeypatch, expect=3, at_start=True)

    assert [c.kwargs["after"] for c in list_items.await_args_list] == ["msg_a", "msg_a"]
    assert _shown(events) == ["input:msg_a", "input:msg_c", "message:msg_b"]


async def test_new_session_catches_up_from_the_start_and_quiet_stream_still_renders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            raise httpx.ReadError("dropped before the first event")
        assert opened is not None
        opened.set()
        # A server without the ready heartbeat: accepted, then silent.
        await asyncio.Event().wait()
        yield  # pragma: no cover

    user = {"id": "msg_u", "type": "message", "role": "user", "content": []}
    list_items = AsyncMock(return_value=_page(user, _reply("msg_r")))
    events = await _pump(stream, list_items, monkeypatch, expect=2, at_start=True)

    assert [c.kwargs["after"] for c in list_items.await_args_list] == [None]
    assert _shown(events) == ["input:msg_u", "message:msg_r"]


async def test_unknown_position_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            raise httpx.ReadError("dropped")
        yield _done(_reply("msg_live"))
        await asyncio.Event().wait()

    list_items = AsyncMock()
    events = await _pump(stream, list_items, monkeypatch, expect=1)
    list_items.assert_not_awaited()
    assert _shown(events) == ["message:msg_live"]


def _stored(*items: dict[str, object]) -> AsyncMock:
    """A cursor-aware ``list_items``: pages of the catch-up limit after ``after``."""

    async def list_items(session_id: str, *, after: str | None = None, limit: int = 100):
        ids = [item["id"] for item in items]
        start = 0 if after is None else ids.index(after) + 1
        window = list(items[start : start + limit])
        return PaginatedList(data=window, has_more=start + limit < len(items))

    return AsyncMock(side_effect=list_items)


async def test_identical_text_under_distinct_ids_is_neither_merged_nor_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            yield _consumed("msg_user", "hi")
            yield _done(_reply("msg_one", "Done."))
            raise httpx.RemoteProtocolError("peer closed connection")
        assert opened is not None
        opened.set()
        # The next turn's input is consumed before its identical reply.
        yield _consumed("msg_next", "again")
        yield _done(_reply("run_two", "Done."))
        await asyncio.Event().wait()
        yield  # pragma: no cover

    user = {"id": "msg_user", "type": "message", "role": "user", "content": []}
    list_items = _stored(user, _reply("msg_one", "Done."), _reply("msg_two", "Done."))
    events = await _pump(stream, list_items, monkeypatch, expect=5, at_start=True)

    # msg_one was shown live; msg_two is the one the stream missed.
    assert _shown(events) == [
        "input:msg_user",
        "message:msg_one",
        "message:msg_two",
        "input:msg_next",
        "message:run_two",
    ]


async def test_catch_up_reads_past_pages_of_items_already_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A long turn: more shown tool items than one page, then one missed reply.
    shown = [(f"fc_{i}", f"call_{i}") for i in range(150)]
    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            yield _consumed("msg_user", "hi")
            for item_id, call_id in shown:
                yield _done(
                    {
                        "id": f"run_{item_id}",
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "t",
                        "output": "ok",
                    }
                )
            raise httpx.RemoteProtocolError("peer closed connection")
        assert opened is not None
        opened.set()
        await asyncio.Event().wait()
        yield  # pragma: no cover

    user = {"id": "msg_user", "type": "message", "role": "user", "content": []}
    stored = [
        user,
        *(
            {"id": item_id, "type": "function_call", "call_id": call_id, "name": "t"}
            for item_id, call_id in shown
        ),
        _reply("msg_missed", "the missed reply"),
    ]
    list_items = _stored(*stored)
    expected = [
        "input:msg_user",
        *(f"function_call:run_{item_id}" for item_id, _ in shown),
        "message:msg_missed",
    ]
    events = await _pump(stream, list_items, monkeypatch, expect=len(expected), at_start=True)

    # Two pages after the newest item shown, the second one carrying the reply.
    assert [c.kwargs["after"] for c in list_items.await_args_list] == ["msg_user", "fc_99"]
    assert _shown(events) == expected


async def test_in_progress_tool_call_does_not_stand_in_for_the_completed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            yield _consumed("msg_user", "hi")
            raise httpx.ReadError("dropped")
        assert opened is not None
        opened.set()
        # The live tail repeats the caught-up call, through its transient states.
        yield _done({**_tool("fc_live_1", "function_call"), "status": "in_progress"})
        yield _done({**_tool("fc_live_2", "function_call"), "status": "completed"})
        yield _done(_tool("fco_live", "function_call_output"))
        yield _done(_reply("msg_next", "next"))
        await asyncio.Event().wait()

    list_items = AsyncMock(
        return_value=_page(
            {**_tool("fc_stored", "function_call"), "status": "completed"},
            _tool("fco_stored", "function_call_output"),
        )
    )
    events = await _pump(stream, list_items, monkeypatch, expect=5, at_start=True)

    assert _shown(events) == [
        "input:msg_user",
        "function_call:fc_stored",
        "function_call_output:fco_stored",
        "function_call:fc_live_1",
        "message:msg_next",
    ]


async def test_held_text_of_every_recovered_reply_is_dropped_up_to_the_first_new_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.schemas import OutputTextDeltaEvent

    def delta(text: str) -> OutputTextDeltaEvent:
        return OutputTextDeltaEvent(type="response.output_text.delta", delta=text)

    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            yield _consumed("msg_user", "hi")
            raise httpx.ReadError("dropped")
        assert opened is not None
        opened.set()
        # Queued behind the catch-up read: both replies it renders, then new text.
        # A transient tool state isn't stored, so it doesn't end the overlap.
        yield _done({**_tool("fc_live", "function_call"), "status": "in_progress"})
        yield delta("reply A")
        yield _done(_reply("a_live", "reply A"))
        yield delta("reply B")
        yield _done(_reply("b_live", "reply B"))
        yield delta("fresh")
        yield _done(_reply("f_live", "fresh"))
        yield delta("after")
        await asyncio.Event().wait()

    stored = _page(_reply("a_st", "reply A"), _reply("b_st", "reply B"))
    list_items = AsyncMock(return_value=stored)
    events = await _pump(stream, list_items, monkeypatch, expect=5, at_start=True)

    assert _shown(events) == [
        "input:msg_user",
        "message:a_st",
        "message:b_st",
        "function_call:fc_live",
        "message:f_live",
    ]
    assert [e.delta for e in events if isinstance(e, OutputTextDeltaEvent)] == ["after"]


def _status(status: str) -> object:
    from omnigent.server.schemas import SessionStatusEvent

    return SessionStatusEvent(type="session.status", conversation_id="conv_1", status=status)


async def test_a_turn_queued_behind_the_read_prints_once_and_its_end_closes_the_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.schemas import OutputTextDeltaEvent

    opens = 0

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        nonlocal opens
        opens += 1
        if opens == 1:
            yield _consumed("msg_user", "hi")
            raise httpx.ReadError("dropped")
        assert opened is not None
        opened.set()
        # A whole turn queued behind the catch-up read, which renders it.
        yield _status("running")
        yield _consumed("msg_q", "question")
        yield OutputTextDeltaEvent(type="response.output_text.delta", delta="Done.")
        yield _done(_reply("run_a", "Done."))
        yield _status("idle")
        # A later, separately stored reply with the same text.
        yield _done(_reply("msg_b", "Done."))
        await asyncio.Event().wait()

    question = {"id": "msg_q", "type": "message", "role": "user", "content": []}
    list_items = AsyncMock(return_value=_page(question, _reply("msg_a", "Done.")))
    events = await _pump(stream, list_items, monkeypatch, expect=4, at_start=True)

    assert _shown(events) == ["input:msg_user", "input:msg_q", "message:msg_a", "message:msg_b"]
    assert not [e for e in events if isinstance(e, OutputTextDeltaEvent)]
