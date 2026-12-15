"""After a stream gap or on attach, the REPL prompts once for pending approvals not yet shown."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from omnigent_client import OmnigentClient, StreamHooks
from omnigent_client._sessions import Session

from omnigent.repl import _repl as repl_mod
from omnigent.server.schemas import ElicitationRequestEvent
from tests._helpers.polling import poll_until_async


def _elicitation(elicitation_id: str) -> dict[str, Any]:
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {"message": "Confirm this message.", "phase": "request"},
    }


def _snapshot(*elicitation_ids: str) -> Session:
    return Session.from_dict(
        {
            "id": "conv_1",
            "agent_id": "ag_1",
            "status": "waiting",
            "created_at": 1,
            "pending_elicitations": [_elicitation(e) for e in elicitation_ids],
        }
    )


def _adapter(stream: object, get: AsyncMock) -> repl_mod._SessionsChatReplAdapter:
    client = Mock(spec=OmnigentClient)
    client.sessions = SimpleNamespace(stream=stream, get=get)
    adapter = repl_mod._SessionsChatReplAdapter(client=client, agent_name="test-agent")
    adapter._session_id = "conv_1"
    return adapter


def _prompts_of(events: list[object]) -> list[ElicitationRequestEvent]:
    return [e for e in events if isinstance(e, ElicitationRequestEvent)]


def _prompted(events: list[object]) -> list[str]:
    return [e.elicitation_id for e in _prompts_of(events)]


async def test_reopen_prompts_for_approvals_published_in_the_gap_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens: list[asyncio.Event | None] = []

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        opens.append(opened)
        if len(opens) == 1:
            yield ElicitationRequestEvent.model_validate(_elicitation("elic_live"))
            raise httpx.RemoteProtocolError("peer closed connection")
        if len(opens) == 2:
            raise httpx.ConnectError("502 while reopening")
        assert opened is not None
        opened.set()
        # Published just as the stream came up: in the snapshot and live too.
        yield ElicitationRequestEvent.model_validate(_elicitation("elic_gap"))
        await asyncio.Event().wait()

    get = AsyncMock(return_value=_snapshot("elic_live", "elic_gap"))
    adapter = _adapter(stream, get)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(repl_mod.asyncio, "sleep", lambda _s: real_sleep(0))
    events: list[object] = []
    adapter._on_event = events.append
    task = asyncio.create_task(adapter._stream_pump())
    try:
        for _ in range(200):
            await real_sleep(0.01)
            if len(opens) == 3 and get.await_count:
                await real_sleep(0.05)
                break
    finally:
        task.cancel()

    # One slim read, by the reopen that came up, never the first open.
    assert get.await_count == 1
    assert get.await_args.kwargs == {
        "include_items": False,
        "include_liveness": False,
        "include_live_status": False,
        "include_usage": False,
    }
    assert _prompted(events) == ["elic_live", "elic_gap"]


async def test_attach_prompts_for_pending_approvals_once() -> None:
    get = AsyncMock(return_value=_snapshot("elic_waiting"))
    adapter = _adapter(Mock(), get)
    events: list[object] = []
    adapter._on_event = events.append

    await adapter.show_pending_elicitations()
    await adapter.show_pending_elicitations()

    assert _prompted(events) == ["elic_waiting"]


async def test_failed_snapshot_read_prompts_nothing() -> None:
    get = AsyncMock(side_effect=httpx.ConnectError("down"))
    adapter = _adapter(Mock(), get)
    events: list[object] = []
    adapter._on_event = events.append

    await adapter.show_pending_elicitations()

    assert events == []


async def test_replayed_approvals_wait_for_their_own_answers() -> None:
    # Two approvals already pending on attach share the terminal's one
    # approval slot: the second must not decline the first.
    state = repl_mod._ApprovalState()

    async def hook(ctx: Any) -> bool:
        return await state.begin(ctx.policy_name, ctx.phase, elicitation_id=ctx.elicitation_id)

    get = AsyncMock(return_value=_snapshot("elic_a", "elic_b"))
    adapter = _adapter(Mock(), get)
    adapter._hooks = StreamHooks(on_elicitation_request=hook)
    resolve = AsyncMock(return_value=None)
    adapter._client.sessions.resolve_elicitation = resolve
    tasks: list[asyncio.Task[None]] = []
    adapter._on_event = lambda ev: tasks.append(
        asyncio.create_task(
            adapter._handle_elicitation("conv_1", repl_mod._server_event_to_sdk_event(ev))
        )
    )

    await adapter.show_pending_elicitations()
    await poll_until_async(lambda: state.pending)
    assert resolve.await_count == 0
    assert state._current_elicitation_id == "elic_a"

    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await poll_until_async(lambda: state._current_elicitation_id == "elic_b")
    state.resolve_verdict(repl_mod._ApprovalVerdict.REFUSE)
    await asyncio.gather(*tasks)

    assert [(c.args[1], c.args[2]["action"]) for c in resolve.await_args_list] == [
        ("elic_a", "accept"),
        ("elic_b", "decline"),
    ]


async def test_overlapping_snapshot_reads_and_live_copy_prompt_once() -> None:
    # Attach and reconnect snapshot reads both list the prompt, then its
    # queued live copy arrives on the stream.
    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        yield ElicitationRequestEvent.model_validate(_elicitation("elic_x"))
        await asyncio.Event().wait()

    adapter = _adapter(stream, AsyncMock())
    events: list[object] = []
    adapter._on_event = events.append
    adapter._show_pending_elicitations([_elicitation("elic_x")])
    adapter._show_pending_elicitations([_elicitation("elic_x")])
    task = asyncio.create_task(adapter._stream_pump())
    try:
        await asyncio.wait_for(adapter._stream_ready.wait(), 5)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()

    assert _prompted(events) == ["elic_x"]


async def test_undelivered_answer_prompts_again_after_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_sleep = asyncio.sleep
    monkeypatch.setattr(repl_mod.asyncio, "sleep", lambda _s: real_sleep(0))
    get = AsyncMock(return_value=_snapshot("elic_x"))
    adapter = _adapter(Mock(), get)
    adapter._hooks = StreamHooks(on_elicitation_request=AsyncMock(return_value=True))
    adapter._client.sessions.resolve_elicitation = AsyncMock(
        side_effect=httpx.ConnectError("down")
    )
    events: list[object] = []
    adapter._on_event = events.append

    await adapter.show_pending_elicitations()
    await adapter._handle_elicitation(
        "conv_1", repl_mod._server_event_to_sdk_event(_prompts_of(events)[0])
    )
    await adapter.show_pending_elicitations()

    assert _prompted(events) == ["elic_x", "elic_x"]


def test_session_snapshot_exposes_pending_elicitations() -> None:
    assert _snapshot("elic_a").pending_elicitations == [_elicitation("elic_a")]
    old_server = Session.from_dict({"id": "c", "agent_id": "a", "status": "idle", "created_at": 1})
    assert old_server.pending_elicitations == []
