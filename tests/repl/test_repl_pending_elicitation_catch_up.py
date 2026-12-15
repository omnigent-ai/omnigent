"""After a stream gap or on attach, the REPL prompts once for pending approvals not yet shown."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from omnigent_client import OmnigentClient, StreamHooks
from omnigent_client._errors import ServerError
from omnigent_client._sessions import Session

from omnigent.repl import _repl as repl_mod
from omnigent.server.schemas import (
    ElicitationRequestEvent,
    ElicitationResolvedEvent,
    SessionHeartbeatEvent,
)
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


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("down"), ServerError("Bad Gateway", 502)],
    ids=["transport", "http-502"],
)
async def test_undelivered_answer_prompts_again_after_reconnect(
    failure: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_sleep = asyncio.sleep
    monkeypatch.setattr(repl_mod.asyncio, "sleep", lambda _s: real_sleep(0))
    get = AsyncMock(return_value=_snapshot("elic_x"))
    adapter = _adapter(Mock(), get)
    adapter._hooks = StreamHooks(on_elicitation_request=AsyncMock(return_value=True))
    resolve = AsyncMock(side_effect=failure)
    adapter._client.sessions.resolve_elicitation = resolve
    events: list[object] = []
    adapter._on_event = events.append

    await adapter.show_pending_elicitations()
    with contextlib.suppress(ServerError):
        await adapter._handle_elicitation(
            "conv_1", repl_mod._server_event_to_sdk_event(_prompts_of(events)[0])
        )
    # The reconnect's read shows it again, and this answer gets through.
    await adapter.show_pending_elicitations()
    resolve.side_effect = None
    await adapter._handle_elicitation(
        "conv_1", repl_mod._server_event_to_sdk_event(_prompts_of(events)[1])
    )

    assert _prompted(events) == ["elic_x", "elic_x"]
    assert resolve.await_args.args[1] == "elic_x"


async def test_approval_answered_elsewhere_while_queued_is_not_shown() -> None:
    # A is open; B, queued behind it, is answered on another client.
    answer_a = asyncio.Event()
    prompted: list[str] = []

    async def hook(ctx: Any) -> bool:
        prompted.append(ctx.elicitation_id)
        if ctx.elicitation_id == "elic_a":
            await answer_a.wait()
        return True

    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        yield ElicitationRequestEvent.model_validate(_elicitation("elic_a"))
        yield ElicitationRequestEvent.model_validate(_elicitation("elic_b"))
        yield ElicitationResolvedEvent(
            type="response.elicitation_resolved", elicitation_id="elic_b", action="accept"
        )
        yield ElicitationRequestEvent.model_validate(_elicitation("elic_c"))
        await asyncio.Event().wait()

    adapter = _adapter(stream, AsyncMock())
    adapter._hooks = StreamHooks(on_elicitation_request=hook)
    resolve = AsyncMock(return_value=None)
    adapter._client.sessions.resolve_elicitation = resolve
    tasks: list[asyncio.Task[None]] = []

    def on_event(ev: object) -> None:
        if isinstance(ev, ElicitationRequestEvent):
            sdk_event = repl_mod._server_event_to_sdk_event(ev)
            tasks.append(asyncio.create_task(adapter._handle_elicitation("conv_1", sdk_event)))

    adapter._on_event = on_event
    pump = asyncio.create_task(adapter._stream_pump())
    try:
        await poll_until_async(lambda: len(tasks) == 3 and prompted == ["elic_a"])
        answer_a.set()
        await asyncio.gather(*tasks)
    finally:
        pump.cancel()

    assert prompted == ["elic_a", "elic_c"]
    assert [c.args[1] for c in resolve.await_args_list] == ["elic_a", "elic_c"]


def _with_real_prompt(
    get: AsyncMock,
) -> tuple[repl_mod._SessionsChatReplAdapter, repl_mod._ApprovalState, AsyncMock, list[Any]]:
    """An adapter on ``conv_1`` with the real prompt hook, routing events as run_repl does."""
    state = repl_mod._ApprovalState()
    fmt = SimpleNamespace(warning="yellow", muted="dim", accent="cyan")
    hook = repl_mod._make_elicitation_prompt(Mock(), fmt, state, server_url="http://srv")
    adapter = _adapter(Mock(), get)
    adapter._hooks = StreamHooks(on_elicitation_request=hook)
    resolve = AsyncMock(return_value=None)
    adapter._client.sessions.resolve_elicitation = resolve
    tasks: list[asyncio.Task[None]] = []

    def on_event(ev: object) -> None:
        if isinstance(ev, ElicitationResolvedEvent):
            state.resolve_elsewhere(ev.elicitation_id, ev.action)
        elif isinstance(ev, ElicitationRequestEvent):
            sdk_event = repl_mod._server_event_to_sdk_event(ev)
            tasks.append(asyncio.create_task(adapter._handle_elicitation("conv_1", sdk_event)))

    adapter._on_event = on_event
    return adapter, state, resolve, tasks


def _url_elicitation(elicitation_id: str, target_session_id: str | None = None) -> dict[str, Any]:
    raw = _elicitation(elicitation_id)
    raw["params"] |= {"mode": "url", "url": "/oauth/authorize"}
    if target_session_id is not None:
        raw["params"]["target_session_id"] = target_session_id
    return raw


@pytest.mark.parametrize("target", [None, "conv_child"], ids=["own", "mirrored-child"])
async def test_url_approval_resolved_in_the_gap_does_not_block_the_next(
    target: str | None,
) -> None:
    # A URL-mode prompt can't be answered here; its resolved event was lost
    # with the stream, so only the reconnect's snapshot can release it. A
    # child's prompt mirrored onto this stream is in this session's snapshot too.
    get = AsyncMock(return_value=_snapshot("elic_a"))
    adapter, state, resolve, tasks = _with_real_prompt(get)
    adapter._show_pending_elicitations([_url_elicitation("elic_a", target)])
    await poll_until_async(lambda: state._current_elicitation_id == "elic_a")

    # A failed read, an older server's snapshot without the field, or one
    # still listing A, proves nothing.
    get.side_effect = httpx.ConnectError("down")
    await adapter.show_pending_elicitations()
    get.side_effect = None
    get.return_value = Session.from_dict(
        {"id": "conv_1", "agent_id": "ag_1", "status": "waiting", "created_at": 1}
    )
    await adapter.show_pending_elicitations()
    get.return_value = _snapshot("elic_a")
    await adapter.show_pending_elicitations()
    assert state._current_elicitation_id == "elic_a"

    # Resolved in the browser while the stream was down; B is now pending.
    get.return_value = _snapshot("elic_b")
    await adapter.show_pending_elicitations()
    await poll_until_async(lambda: state._current_elicitation_id == "elic_b")
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await asyncio.gather(*tasks)

    # No verdict is sent for A, which was settled elsewhere.
    assert [c.args[1:] for c in resolve.await_args_list] == [("elic_b", {"action": "accept"})]


async def test_viewing_another_session_neither_settles_nor_answers_an_open_prompt() -> None:
    get = AsyncMock(return_value=_snapshot("elic_a"))
    adapter, state, resolve, tasks = _with_real_prompt(get)
    adapter._show_pending_elicitations([_elicitation("elic_a")])
    await poll_until_async(lambda: state._current_elicitation_id == "elic_a")

    # Viewing a child: its snapshot doesn't cover the parent's prompt.
    adapter._session_id = "conv_child"
    get.return_value = _snapshot()
    await adapter.show_pending_elicitations()

    assert state._current_elicitation_id == "elic_a"
    resolve.assert_not_awaited()
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await asyncio.gather(*tasks)
    assert [c.args[1:] for c in resolve.await_args_list] == [("elic_a", {"action": "accept"})]


async def test_queued_approval_resolved_in_the_gap_is_not_shown() -> None:
    # A is open, URL prompt B waits behind it; B is resolved elsewhere while
    # the stream is down, so only the reconnect's snapshot says so.
    get = AsyncMock()
    adapter, state, resolve, tasks = _with_real_prompt(get)
    adapter._show_pending_elicitations([_elicitation("elic_a"), _url_elicitation("elic_b")])
    await poll_until_async(lambda: state._current_elicitation_id == "elic_a" and len(tasks) == 2)

    get.return_value = _snapshot("elic_a", "elic_c")
    await adapter.show_pending_elicitations()
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await poll_until_async(lambda: state._current_elicitation_id == "elic_c")
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await asyncio.gather(*tasks)

    assert [c.args[1] for c in resolve.await_args_list] == ["elic_a", "elic_c"]


async def test_viewing_a_child_withdraws_the_parent_prompt_without_a_verdict() -> None:
    # Parent URL prompt A is open; the user dives into a child. A's resolution
    # would no longer reach this stream, so A must not hold the child's B.
    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        yield SessionHeartbeatEvent(type="session.heartbeat")
        await asyncio.Event().wait()

    get = AsyncMock(return_value=_snapshot("elic_a"))
    adapter, state, resolve, tasks = _with_real_prompt(get)
    adapter._client.sessions.stream = stream
    adapter._show_pending_elicitations([_url_elicitation("elic_a")])
    await poll_until_async(lambda: state._current_elicitation_id == "elic_a")

    get.return_value = _snapshot()
    await adapter.view_session("conv_child", read_only=True)
    adapter._show_pending_elicitations([_elicitation("elic_b")])
    await poll_until_async(lambda: state._current_elicitation_id == "elic_b")
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await poll_until_async(lambda: resolve.await_count == 1)
    assert resolve.await_args.args[1] == "elic_b"

    # Back on the parent, A is still pending there, so its snapshot shows it again.
    get.return_value = _snapshot("elic_a")
    await adapter.view_session("conv_1", read_only=False)
    await adapter.show_pending_elicitations()
    await poll_until_async(lambda: state._current_elicitation_id == "elic_a")
    for task in [*tasks, adapter._stream_task]:
        if task is not None:
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    # A was withdrawn locally, never answered: the only verdict sent is B's.
    assert [c.args[1] for c in resolve.await_args_list] == ["elic_b"]


async def test_reask_with_a_resolved_id_missed_in_the_gap_is_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # X is answered, its resolution arrives live, then a re-ask reusing id X
    # is published while the stream is down: only the snapshot has it.
    async def stream(session_id: str, *, opened: asyncio.Event | None = None):
        yield ElicitationResolvedEvent(
            type="response.elicitation_resolved", elicitation_id="elic_x", action="accept"
        )
        await asyncio.Event().wait()

    get = AsyncMock(return_value=_snapshot("elic_x"))
    adapter, state, resolve, tasks = _with_real_prompt(get)
    adapter._client.sessions.stream = stream
    adapter._show_pending_elicitations([_elicitation("elic_x")])
    await poll_until_async(lambda: state._current_elicitation_id == "elic_x")
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await poll_until_async(lambda: resolve.await_count == 1)
    pump = asyncio.create_task(adapter._stream_pump())
    try:
        await poll_until_async(lambda: "elic_x" in adapter._resolved_elicitation_ids)
    finally:
        pump.cancel()

    await adapter.show_pending_elicitations()
    await poll_until_async(lambda: state._current_elicitation_id == "elic_x")
    state.resolve_verdict(repl_mod._ApprovalVerdict.APPROVE_ONCE)
    await asyncio.gather(*tasks)
    assert [c.args[1] for c in resolve.await_args_list] == ["elic_x", "elic_x"]


def test_session_snapshot_exposes_pending_elicitations() -> None:
    assert _snapshot("elic_a").pending_elicitations == [_elicitation("elic_a")]
    old_server = Session.from_dict({"id": "c", "agent_id": "a", "status": "idle", "created_at": 1})
    assert old_server.pending_elicitations is None
