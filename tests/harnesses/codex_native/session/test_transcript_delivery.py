"""Transcript delivery tests for Codex session."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as codex_native_forwarder
from omnigent.harnesses.codex_native.bridge import (
    read_bridge_state,
)
from omnigent.inner.codex_native_executor import CodexNativeExecutor
from omnigent.inner.executor import TurnComplete
from tests._helpers.polling import poll_until_async
from tests.harnesses.codex_native.session._support import (
    _agent_message_delta_event,
    _agent_message_event,
    _completed_event,
    _expected_delta_data,
    _FakeCodexAppServerClient,
    _forwarder_context,
    _recording_forwarder_client,
    _started_event,
    _write_forwarder_bridge,
)


def _failed_event(turn_id: str | None, *, thread_id: str | None = None) -> dict[str, Any]:
    """
    Build a Codex ``turn/failed`` notification.

    :param turn_id: Codex turn id, e.g. ``"turn_123"``, or ``None``
        when testing legacy or malformed terminal events.
    :param thread_id: Optional Codex thread id, e.g. ``"thread_123"``.
    :returns: App-server event payload.
    """
    params: dict[str, Any] = {}
    if turn_id is not None:
        params["turnId"] = turn_id
    if thread_id is not None:
        params["threadId"] = thread_id
    return {"method": "turn/failed", "params": params}


@pytest.mark.parametrize(
    ("initial_active_turn_id", "events", "expected_active_turn_id", "expected_statuses"),
    [
        (None, [_started_event("turn_old")], "turn_old", ["running"]),
        (
            None,
            [_started_event("turn_old"), _completed_event("turn_old")],
            None,
            ["running", "idle"],
        ),
        (
            None,
            [_started_event("turn_old"), _failed_event("turn_old")],
            None,
            ["running", "failed"],
        ),
        (
            None,
            [_completed_event("turn_early", thread_id="thread_123")],
            None,
            ["idle"],
        ),
        (
            None,
            [_failed_event("turn_early", thread_id="thread_123")],
            None,
            ["failed"],
        ),
        (
            None,
            [_completed_event("turn_early", thread_id="thread_other")],
            None,
            [],
        ),
        (
            None,
            [_started_event("turn_old"), _started_event("turn_new"), _completed_event("turn_old")],
            "turn_new",
            ["running", "running"],
        ),
        (
            None,
            [_started_event("turn_old"), _started_event("turn_new"), _failed_event("turn_old")],
            "turn_new",
            ["running", "running"],
        ),
        (
            None,
            [_started_event("turn_old"), _started_event("turn_new"), _completed_event("turn_new")],
            None,
            ["running", "running", "idle"],
        ),
        # A no-id terminal event while turn_old is live is ambiguous: it is
        # ignored, so the active turn stays and no premature idle is posted
        # (the bug that hid the "working" spinner mid-turn).
        (
            None,
            [_started_event("turn_old"), _completed_event(None)],
            "turn_old",
            ["running"],
        ),
        ("turn_new", [_completed_event("turn_old")], "turn_new", []),
        ("turn_new", [_failed_event("turn_old")], "turn_new", []),
        ("turn_new", [_completed_event("turn_new")], None, ["idle"]),
    ],
)
def test_forwarder_tracks_active_turn_across_terminal_event_sequences(
    initial_active_turn_id: str | None,
    events: list[dict[str, Any]],
    expected_active_turn_id: str | None,
    expected_statuses: list[str],
    tmp_path: Path,
) -> None:
    """
    Forwarder turn lifecycle handling is ordered by terminal turn id.

    Rapid web sends can update the active Codex turn before an older
    terminal notification arrives. Matching terminal notifications must
    mark the session idle or failed, while stale terminal notifications
    must leave the newer active turn and session status untouched.

    :param initial_active_turn_id: Active turn id before replaying the
        sequence, e.g. ``"turn_new"``.
    :param events: Codex app-server notifications to replay.
    :param expected_active_turn_id: Expected bridge state after the
        sequence.
    :param expected_statuses: Expected external session status posts.
    :param tmp_path: Temporary bridge directory.
    :returns: None.
    """
    _write_forwarder_bridge(tmp_path, active_turn_id=initial_active_turn_id)
    posted: list[dict[str, Any]] = []

    async def run() -> None:
        """
        Replay the Codex event sequence through the real handler.

        :returns: None.
        """
        async with _recording_forwarder_client(posted) as client:
            for event in events:
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event=event,
                )

    asyncio.run(run())

    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == expected_active_turn_id
    assert [
        payload["data"]["status"]
        for payload in posted
        if payload["type"] == "external_session_status"
    ] == expected_statuses


def test_terminal_turn_clears_control_state_before_blocked_delta_flush(tmp_path: Path) -> None:
    """A slow output flush cannot leave a completed Codex turn steerable."""
    _write_forwarder_bridge(tmp_path, active_turn_id="turn_123")
    posted: list[dict[str, Any]] = []

    async def run() -> None:
        """Block output delivery and inspect bridge control state mid-boundary."""
        flush_entered = asyncio.Event()
        release_flush = asyncio.Event()

        class _BlockingDeltaCoalescer:
            """Delta coalescer that parks the terminal handler in ``flush``."""

            async def flush(self) -> None:
                """Signal entry and wait until the assertion releases delivery."""
                flush_entered.set()
                await release_flush.wait()

        async with _recording_forwarder_client(posted) as client:
            task = asyncio.create_task(
                codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event=_completed_event("turn_123"),
                    delta_coalescer=_BlockingDeltaCoalescer(),  # type: ignore[arg-type]
                )
            )
            await asyncio.wait_for(flush_entered.wait(), timeout=5.0)

            state = read_bridge_state(tmp_path)
            assert state is not None
            assert state.active_turn_id is None
            assert posted == [], "terminal status must still follow pending output delivery"

            release_flush.set()
            await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(run())

    assert [
        payload["data"]["status"]
        for payload in posted
        if payload["type"] == "external_session_status"
    ] == ["idle"]


def test_forwarder_posts_agent_item_after_stale_terminal_event(tmp_path: Path) -> None:
    """
    Stale turn completion does not block newer Codex response mirroring.

    This is the rapid-send failure shape: the web inject path has
    already advanced to ``turn_new`` when a delayed terminal event for
    ``turn_old`` arrives. The stale terminal event must not mark the
    session idle or prevent the newer assistant item from syncing.
    """
    _write_forwarder_bridge(tmp_path, active_turn_id=None)
    posted: list[dict[str, Any]] = []

    async def run() -> None:
        """
        Replay the stale-terminal/new-item sequence.

        :returns: None.
        """
        async with _recording_forwarder_client(posted) as client:
            for event in [
                _started_event("turn_old"),
                _started_event("turn_new"),
                _completed_event("turn_old"),
                _agent_message_event("turn_new", "item_agent", "new response"),
            ]:
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event=event,
                )

    asyncio.run(run())

    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id == "turn_new"
    assert [
        payload["data"]["status"]
        for payload in posted
        if payload["type"] == "external_session_status"
    ] == ["running", "running"]
    assert [
        payload["data"]["item_data"]["content"][0]["text"]
        for payload in posted
        if payload["type"] == "external_conversation_item"
    ] == ["new response"]


@pytest.mark.parametrize(
    ("turn_id", "acknowledged_turn_id", "events_before_ack"),
    [("turn_native", "turn_unstarted", 1), ("turn_web", "turn_web", 3)],
    ids=["busy-thread-ack", "turn-finished-before-ack"],
)
def test_late_web_turn_start_ack_keeps_the_forwarder_turn_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    turn_id: str,
    acknowledged_turn_id: str,
    events_before_ack: int,
) -> None:
    """
    A late ``turn/start`` response keeps the turn state the forwarder recorded.

    Codex 0.142 acknowledges ``turn/start`` on a busy thread with a turn id that
    never starts, and a short web turn can finish before its response is read.
    """
    _write_forwarder_bridge(tmp_path, active_turn_id=None)
    posted: list[dict[str, Any]] = []
    turn_events = [
        _started_event(turn_id),
        _agent_message_delta_event(turn_id, "item_agent", "reply"),
        _completed_event(turn_id),
    ]

    async def run() -> None:
        """Drive the web executor and the forwarder through one bridge directory."""
        async with _recording_forwarder_client(posted) as client:
            coalescer = codex_native_forwarder._OutputTextDeltaCoalescer(
                client, "conv_123", flush_interval_seconds=60.0, flush_char_threshold=1000
            )

            async def forward(event: dict[str, Any]) -> None:
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event=event,
                    delta_coalescer=coalescer,
                )

            class _LateAckClient(_FakeCodexAppServerClient):
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                    super().__init__()

                async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                    assert method == "turn/start", method
                    for event in turn_events[:events_before_ack]:
                        await forward(event)
                    return {
                        "result": {"turn": {"id": acknowledged_turn_id, "status": "inProgress"}}
                    }

            monkeypatch.setattr(
                "omnigent.harnesses.codex_native.app_server.CodexAppServerClient",
                _LateAckClient,
            )
            executor = CodexNativeExecutor(bridge_dir=tmp_path)
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": [{"type": "input_text", "text": "web"}]}],
                    [],
                    "",
                )
            ]
            assert [type(event) for event in events] == [TurnComplete]

            for event in turn_events[events_before_ack:]:
                await forward(event)
            await coalescer.close()

    asyncio.run(run())

    assert [
        payload["data"] for payload in posted if payload["type"] == "external_output_text_delta"
    ] == [_expected_delta_data("reply", turn_id, "item_agent")]
    assert [
        payload["data"]["status"]
        for payload in posted
        if payload["type"] == "external_session_status"
    ] == ["running", "idle"]
    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.active_turn_id is None


def test_forwarder_posts_user_message_on_assistant_item_started(tmp_path: Path) -> None:
    """
    The user message is recovered when the assistant STARTS, not finishes.

    On a fresh thread the live ``userMessage`` event can be missed. If
    recovery waited for the assistant's ``item/completed``, the assistant
    text deltas would already have streamed into a bubble rendered ABOVE
    the still-pending user bubble. Recovering at the assistant's
    ``item/started`` — which fires before any delta — commits the user
    message first, so the web UI renders the question above the reply.
    """
    posted: list[dict[str, Any]] = []

    resume_response = {
        "result": {
            "thread": {
                "id": "thread_123",
                "turns": [
                    {
                        "id": "turn_123",
                        "items": [
                            {
                                "type": "userMessage",
                                "id": "item-1",
                                "content": [{"type": "text", "text": "hello codex"}],
                            }
                        ],
                    }
                ],
            }
        }
    }
    fake_client = _FakeCodexAppServerClient(response=resume_response)
    forwarder_state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123",
        codex_client=fake_client,  # type: ignore[arg-type]
    )

    async def run() -> None:
        """
        Deliver the assistant's ``item/started`` with the user missed live.

        :returns: None.
        """
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "item/started",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_123",
                        "item": {"type": "agentMessage", "id": "msg_live"},
                    },
                },
                expected_thread_id="thread_123",
                forwarder_state=forwarder_state,
            )

    asyncio.run(run())

    items = [p for p in posted if p["type"] == "external_conversation_item"]
    # The user message is posted at assistant-start (before any delta),
    # so it lands first and the assistant streams below it.
    assert [p["data"]["item_data"]["role"] for p in items] == ["user"]
    assert items[0]["data"]["item_data"]["content"][0]["text"] == "hello codex"
    # The recovery issued exactly one resume to fetch the user message, and
    # the turn is now marked so the item/completed backstop won't re-post.
    assert [method for method, _ in fake_client.requests] == ["thread/resume"]
    assert forwarder_state.has_posted_user_message("turn_123")


def test_forwarder_posts_codex_user_and_agent_messages(tmp_path: Path) -> None:
    """
    Codex app-server completed message items are translated into
    external conversation items for the Omnigent session stream.
    """
    posted: list[dict[str, Any]] = []

    async def run() -> None:
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "item/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_123",
                        "item": {
                            "type": "userMessage",
                            "id": "item_user",
                            "content": [{"type": "text", "text": "hello codex"}],
                        },
                        "completedAtMs": 1,
                    },
                },
            )
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "item/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_123",
                        "item": {
                            "type": "agentMessage",
                            "id": "item_agent",
                            "text": "hello from codex",
                            "phase": None,
                            "memoryCitation": None,
                        },
                        "completedAtMs": 2,
                    },
                },
            )

    asyncio.run(run())

    assert posted == [
        {
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello codex"}],
                },
                "response_id": "codex_turn_123",
                "source_id": "thread_123:turn_123:item_user",
            },
        },
        {
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "assistant",
                    "agent": "codex-native-ui",
                    "content": [{"type": "output_text", "text": "hello from codex"}],
                },
                "response_id": "codex_turn_123",
                "message_id": "codex:thread_123:turn_123:agentMessage:item_agent",
                "source_id": "thread_123:turn_123:item_agent",
            },
        },
    ]


def test_forwarder_recovers_missed_user_message_before_assistant(tmp_path: Path) -> None:
    """
    A missed live ``userMessage`` is recovered before the assistant reply.

    On a fresh thread the forwarder can subscribe after ``turn/start``, so
    the early ``userMessage`` event streams past before the subscription
    lands and only the ``agentMessage`` arrives live. Without recovery the
    assistant reply would be posted first and the resume backfill would
    add the user message after it, inverting the web bubbles. The
    forwarder must resume to recover the turn's user message and post it
    BEFORE the reply so Omnigent assigns it the earlier position.
    """
    posted: list[dict[str, Any]] = []

    # Resume returns the full turn (user then assistant) with Codex's
    # positional resume ids; the recovery reads the userMessage from it.
    resume_response = {
        "result": {
            "thread": {
                "id": "thread_123",
                "turns": [
                    {
                        "id": "turn_123",
                        "items": [
                            {
                                "type": "userMessage",
                                "id": "item-1",
                                "content": [{"type": "text", "text": "hello codex"}],
                            },
                            {"type": "agentMessage", "id": "item-2", "text": "hello from codex"},
                        ],
                    }
                ],
            }
        }
    }
    fake_client = _FakeCodexAppServerClient(response=resume_response)
    forwarder_state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123",
        codex_client=fake_client,  # type: ignore[arg-type]
    )

    async def run() -> None:
        """
        Deliver only the assistant message live (user message missed).

        :returns: None.
        """
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event=_agent_message_event("turn_123", "msg_live", "hello from codex"),
                expected_thread_id="thread_123",
                forwarder_state=forwarder_state,
            )

    asyncio.run(run())

    items = [p for p in posted if p["type"] == "external_conversation_item"]
    roles = [p["data"]["item_data"]["role"] for p in items]
    # User recovered and posted first, then the assistant reply.
    assert roles == ["user", "assistant"]
    assert items[0]["data"]["item_data"]["content"][0]["text"] == "hello codex"
    assert items[1]["data"]["item_data"]["content"][0]["text"] == "hello from codex"
    # The recovery issued exactly one resume to fetch the user message.
    assert [method for method, _ in fake_client.requests] == ["thread/resume"]


@pytest.mark.parametrize(("input_count", "seen_live"), [(1, False), (2, False), (2, True)])
def test_forwarder_recovers_user_receipts_from_an_unloaded_completed_turn(
    tmp_path: Path, input_count: int, seen_live: bool
) -> None:
    """An unloaded terminal notification must not lose the turn's native user records."""
    posted: list[dict[str, Any]] = []
    native_items = [
        {
            "type": "userMessage",
            "id": f"native_user_{index}",
            "clientId": str(index + 1) * 32,
            "content": [{"type": "text", "text": f"input {index}"}],
        }
        for index in range(input_count)
    ]
    fake_client = _FakeCodexAppServerClient(
        response={
            "result": {
                "data": [{"turnId": "turn_123", "item": item} for item in native_items],
                "nextCursor": None,
            }
        }
    )
    forwarder_state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123",
        codex_client=fake_client,  # type: ignore[arg-type]
    )
    _write_forwarder_bridge(tmp_path, active_turn_id="turn_123")

    async def run() -> None:
        async with _recording_forwarder_client(posted) as client:
            if seen_live:
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event={
                        "method": "item/completed",
                        "params": {
                            "threadId": "thread_123",
                            "turnId": "turn_123",
                            "item": native_items[0],
                        },
                    },
                    expected_thread_id="thread_123",
                    forwarder_state=forwarder_state,
                )
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turn": {
                            "id": "turn_123",
                            "status": "completed",
                            "items": [],
                            "itemsView": "notLoaded",
                        },
                    },
                },
                expected_thread_id="thread_123",
                codex_client=fake_client,  # type: ignore[arg-type]
                forwarder_state=forwarder_state,
            )

    asyncio.run(run())

    receipts = [item for item in posted if item["type"] == "external_conversation_item"]
    assert [item["data"]["item_data"]["content"][0]["text"] for item in receipts] == [
        f"input {index}" for index in range(input_count)
    ]
    assert [item["data"]["delivery_attempt_id"] for item in receipts] == [
        item["clientId"] for item in native_items
    ]
    assert all(item["data"]["response_id"] == "codex_turn_123" for item in receipts)
    assert posted.index(receipts[-1]) < next(
        index
        for index, item in enumerate(posted)
        if item["type"] == "external_session_status" and item["data"]["status"] == "idle"
    )


@pytest.mark.parametrize(
    "case",
    [
        "complete",
        "read_failed",
        "read_timeout",
        "binding_changed",
        "page_limit",
        "repeated_cursor",
        "continued_snapshot",
        "wrong_turn",
    ],
)
def test_terminal_receipt_snapshot_finishes_before_posting(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_native_forwarder, "_TERMINAL_RECEIPT_RECOVERY_TIMEOUT_SECONDS", 0.05)
    posted: list[dict[str, Any]] = []
    native_items = [
        {
            "type": "userMessage",
            "id": f"native_{index}",
            "clientId": str(index + 1) * 32,
            "content": [{"type": "text", "text": f"input {index}"}],
        }
        for index in range(2)
    ]

    class PagedClient(_FakeCodexAppServerClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            self.requests.append((method, params))
            if method != "thread/items/list":
                return {"result": {}}
            assert not [
                event for event in posted if event["type"] == "external_conversation_item"
            ], "No receipt may escape an incomplete snapshot"
            assert params["threadId"] == "thread_123" and params["turnId"] == "turn_123"
            assert params["sortDirection"] == "asc"
            page = sum(method == "thread/items/list" for method, _ in self.requests)
            if page == 1:
                return {
                    "result": {
                        "data": [{"turnId": "turn_123", "item": native_items[0]}],
                        "nextCursor": "next",
                    }
                }
            if case == "read_failed":
                raise RuntimeError("history unavailable")
            if case == "read_timeout":
                await asyncio.Event().wait()
            if case == "binding_changed":
                _write_forwarder_bridge(tmp_path, active_turn_id=None, session_id="replacement")
            if case == "wrong_turn":
                return {"result": {"data": [{"turnId": "other", "item": native_items[1]}]}}
            next_cursor = (
                f"next-{page}"
                if case == "page_limit" or (case == "continued_snapshot" and page < 5)
                else "next"
                if case == "repeated_cursor"
                else None
            )
            return {
                "result": {
                    "data": [{"turnId": "turn_123", "item": item} for item in native_items],
                    "nextCursor": next_cursor,
                }
            }

    fake_client = PagedClient()
    state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123", codex_client=fake_client
    )  # type: ignore[arg-type]
    _write_forwarder_bridge(tmp_path, active_turn_id="turn_123")

    async def run() -> None:
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turn": {
                            "id": "turn_123",
                            "status": "completed",
                            "items": [],
                            "itemsView": "notLoaded",
                        },
                    },
                },
                expected_thread_id="thread_123",
                codex_client=fake_client,
                forwarder_state=state,  # type: ignore[arg-type]
            )
            if case == "continued_snapshot":
                assert not [
                    item for item in posted if item["type"] == "external_conversation_item"
                ]
                worker = asyncio.create_task(
                    codex_native_forwarder._continue_terminal_receipt_recovery(
                        client, fake_client, bridge_dir=tmp_path, forwarder_state=state
                    )
                )
                try:
                    await poll_until_async(lambda: not state.pending_receipt_turns, timeout_s=1)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())
    receipts = [item for item in posted if item["type"] == "external_conversation_item"]
    assert [item["data"]["item_data"]["content"][0]["text"] for item in receipts] == (
        ["input 0", "input 1"] if case in {"complete", "continued_snapshot"} else []
    )
    assert sum(method == "thread/items/list" for method, _ in fake_client.requests) <= (
        5 if case == "continued_snapshot" else 4
    )
    assert [
        item["data"]["status"] for item in posted if item["type"] == "external_session_status"
    ] == ["idle"]


@pytest.mark.parametrize("native_status", ["completed", "failed", "interrupted"])
@pytest.mark.parametrize("has_receipt", [False, True])
def test_terminal_receipt_recovery_preserves_the_native_outcome(
    tmp_path: Path, native_status: str, has_receipt: bool
) -> None:
    posted: list[dict[str, Any]] = []
    item = {
        "type": "userMessage",
        "id": "native_user",
        "clientId": "a" * 32,
        "content": [{"type": "text", "text": "input"}],
    }
    fake_client = _FakeCodexAppServerClient(
        response={
            "result": {
                "data": [{"turnId": "turn_123", "item": item}] if has_receipt else [],
                "nextCursor": None,
            }
        }
    )
    state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123", codex_client=fake_client
    )  # type: ignore[arg-type]
    _write_forwarder_bridge(tmp_path, active_turn_id="turn_123")

    async def run() -> None:
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turn": {
                            "id": "turn_123",
                            "status": native_status,
                            "items": [],
                            "itemsView": "notLoaded",
                        },
                    },
                },
                expected_thread_id="thread_123",
                codex_client=fake_client,
                forwarder_state=state,  # type: ignore[arg-type]
            )

    asyncio.run(run())
    receipts = [event for event in posted if event["type"] == "external_conversation_item"]
    assert len(receipts) == int(has_receipt)
    statuses = [
        event["data"]["status"] for event in posted if event["type"] == "external_session_status"
    ]
    assert statuses == ["failed" if native_status == "failed" else "idle"]
    assert any(event["type"] == "external_session_interrupted" for event in posted) == (
        native_status == "interrupted"
    )


@pytest.mark.parametrize("later_receipt", ["live", "hydrated"])
def test_older_unavailable_receipt_is_recovered_before_a_later_turn(
    tmp_path: Path, later_receipt: str
) -> None:
    posted: list[dict[str, Any]] = []
    native_items = {
        turn: {
            "type": "userMessage",
            "id": f"native_{turn}",
            "clientId": str(index + 1) * 32,
            "content": [{"type": "text", "text": turn}],
        }
        for index, turn in enumerate(("turn_old", "turn_new"))
    }

    class HistoryClient(_FakeCodexAppServerClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            self.requests.append((method, params))
            if method != "thread/items/list":
                return {"result": {}}
            target = params["turnId"]
            count = sum(m == method and p["turnId"] == target for m, p in self.requests)
            if target == "turn_old" and count == 1:
                raise RuntimeError("temporarily unreadable native history")
            return {
                "result": {
                    "data": [{"turnId": target, "item": native_items[target]}],
                    "nextCursor": None,
                }
            }

    native = HistoryClient()
    state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123", codex_client=native
    )  # type: ignore[arg-type]
    _write_forwarder_bridge(tmp_path, active_turn_id="turn_old")

    async def run() -> None:
        async with _recording_forwarder_client(posted) as client:

            async def completed(turn_id: str) -> None:
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event={
                        "method": "turn/completed",
                        "params": {
                            "threadId": "thread_123",
                            "turn": {
                                "id": turn_id,
                                "status": "completed",
                                "items": [],
                                "itemsView": "notLoaded",
                            },
                        },
                    },
                    expected_thread_id="thread_123",
                    codex_client=native,
                    forwarder_state=state,  # type: ignore[arg-type]
                )

            await completed("turn_old")
            assert not [event for event in posted if event["type"] == "external_conversation_item"]
            assert list(state.pending_receipt_turns["thread_123"]) == ["turn_old"]
            _write_forwarder_bridge(tmp_path, active_turn_id="turn_new")
            if later_receipt == "hydrated":
                await completed("turn_new")
            else:
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event={
                        "method": "item/completed",
                        "params": {
                            "threadId": "thread_123",
                            "turnId": "turn_new",
                            "item": native_items["turn_new"],
                        },
                    },
                    expected_thread_id="thread_123",
                    forwarder_state=state,
                )

    asyncio.run(run())
    receipts = [event for event in posted if event["type"] == "external_conversation_item"]
    assert [event["data"]["response_id"] for event in receipts] == [
        "codex_turn_old",
        "codex_turn_new",
    ]
    assert [event["data"]["delivery_attempt_id"] for event in receipts] == ["1" * 32, "2" * 32]
    assert state.pending_receipt_turns == {}


def test_recovered_receipt_requires_server_identity_support(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []
    paths: list[str] = []
    server_supports_identity = False
    item = {
        "type": "userMessage",
        "id": "native_user",
        "clientId": "a" * 32,
        "content": [{"type": "text", "text": "input"}],
    }
    fake_client = _FakeCodexAppServerClient(
        response={"result": {"data": [{"turnId": "turn_123", "item": item}], "nextCursor": None}}
    )
    state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123", codex_client=fake_client
    )  # type: ignore[arg-type]
    _write_forwarder_bridge(tmp_path, active_turn_id="turn_123")

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        paths.append(request.url.path)
        if request.url.path.endswith("/native-user-receipts") and not server_supports_identity:
            return httpx.Response(404)
        posted.append(json.loads(request.content))
        return httpx.Response(202, json={"queued": False})

    async def run() -> None:
        nonlocal server_supports_identity
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1", transport=httpx.MockTransport(handler)
        ) as client:
            event = {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread_123",
                    "turn": {
                        "id": "turn_123",
                        "status": "completed",
                        "items": [],
                        "itemsView": "notLoaded",
                    },
                },
            }
            for support in (False, True):
                server_supports_identity = support
                await codex_native_forwarder._handle_event(
                    client,
                    **_forwarder_context(client, tmp_path),
                    event=event,
                    expected_thread_id="thread_123",
                    codex_client=fake_client,
                    forwarder_state=state,  # type: ignore[arg-type]
                )
                assert len(
                    [p for p in posted if p["type"] == "external_conversation_item"]
                ) == int(support)

    asyncio.run(run())
    assert sum(path.endswith("/native-user-receipts") for path in paths) == 2


def test_forwarder_skips_user_recovery_when_user_seen_live(tmp_path: Path) -> None:
    """
    No recovery resume fires when the user message arrived live.

    On the happy path the live stream delivers ``userMessage`` before
    ``agentMessage``, so the forwarder must NOT issue a spurious
    ``thread/resume`` when the reply arrives — the turn is already known
    to have a posted user message.
    """
    posted: list[dict[str, Any]] = []

    fake_client = _FakeCodexAppServerClient()
    forwarder_state = codex_native_forwarder._CodexForwarderState(
        parent_session_id="conv_123",
        codex_client=fake_client,  # type: ignore[arg-type]
    )

    async def run() -> None:
        """
        Deliver the user message then the assistant message live.

        :returns: None.
        """
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "item/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_123",
                        "item": {
                            "type": "userMessage",
                            "id": "msg_user_live",
                            "content": [{"type": "text", "text": "hello codex"}],
                        },
                    },
                },
                expected_thread_id="thread_123",
                forwarder_state=forwarder_state,
            )
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event=_agent_message_event("turn_123", "msg_live", "hello from codex"),
                expected_thread_id="thread_123",
                forwarder_state=forwarder_state,
            )

    asyncio.run(run())

    roles = [
        p["data"]["item_data"]["role"] for p in posted if p["type"] == "external_conversation_item"
    ]
    assert roles == ["user", "assistant"]
    # The live user message satisfied the ordering guarantee; no resume.
    assert fake_client.requests == []


def test_forwarder_marks_codex_skill_user_message_as_meta(tmp_path: Path) -> None:
    """
    Codex ``<skill>`` user messages are hidden durable context.

    Codex persists skill bodies as user messages wrapped in
    ``<skill>...</skill>``. The forwarder must preserve that message
    for Omnigent resume/history replay while tagging it ``is_meta`` so UI
    clients can hide it.
    """
    posted: list[dict[str, Any]] = []

    async def run() -> None:
        """
        Replay one normal and one Codex skill user-message item.

        :returns: None.
        """
        async with _recording_forwarder_client(posted) as client:
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "item/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_normal",
                        "item": {
                            "type": "userMessage",
                            "id": "item_user_normal",
                            "content": [{"type": "text", "text": "hello"}],
                        },
                    },
                },
            )
            await codex_native_forwarder._handle_event(
                client,
                **_forwarder_context(client, tmp_path),
                event={
                    "method": "item/completed",
                    "params": {
                        "threadId": "thread_123",
                        "turnId": "turn_skill",
                        "item": {
                            "type": "userMessage",
                            "id": "item_user_skill",
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        "<skill>\n<name>grill-me</name>\nAsk questions.\n</skill>"
                                    ),
                                }
                            ],
                        },
                    },
                },
            )

    asyncio.run(run())

    assert len(posted) == 2
    normal_data = posted[0]["data"]["item_data"]
    skill_data = posted[1]["data"]["item_data"]
    assert "is_meta" not in normal_data
    assert skill_data["is_meta"] is True
    assert skill_data["content"][0]["text"].startswith("<skill>")
