"""Tests for SSE reconnect gap-fill in OpenCodeNativeForwarder.

After an SSE reconnect the forwarder re-reads v2 history past its cursor so
content produced during the disconnect window is delivered exactly once, and
content produced before the drop is never re-posted.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.opencode_native.forwarder as fwd_mod
from omnigent.harnesses.opencode_native.bridge import (
    OpenCodeNativeBridgeState,
    read_bridge_state,
    write_bridge_state,
)
from omnigent.harnesses.opencode_native.client import OpenCodeEvent
from tests.opencode_v2_fixtures import load_messages

_SESSION = "ses_reconnect"


class _RecordingServerClient:
    """httpx-shaped stub recording Omnigent event POSTs."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []

    async def post(self, url: str, *, json: dict[str, Any]) -> httpx.Response:
        self.posts.append((url, json))
        request = httpx.Request("POST", url)
        if json.get("type") == "external_subagent_start":
            return httpx.Response(200, json={"child_session_id": "conv_child"}, request=request)
        return httpx.Response(200, request=request)


class _FakeOpenCodeClient:
    """Fake v2 OpenCode client: one event batch per SSE connection."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.messages_by_session: dict[str, list[dict[str, Any]]] = {}
        self.message_snapshots: list[list[dict[str, Any]]] = []
        self._message_snapshot_index = 0
        self.after_ids: list[str | None] = []
        self._event_batches: list[list[OpenCodeEvent]] = []
        self._batch_index = 0
        self.permission_replies: list[tuple[str, str, str]] = []
        self.pending_permissions: dict[str, list[dict[str, Any]]] = {}

    async def list_messages(
        self, session_id: str, *, after_id: str | None = None
    ) -> list[dict[str, Any]]:
        self.after_ids.append(after_id)
        if session_id in self.messages_by_session:
            messages = self.messages_by_session[session_id]
        elif self._message_snapshot_index < len(self.message_snapshots):
            messages = self.message_snapshots[self._message_snapshot_index]
            self._message_snapshot_index += 1
        else:
            messages = self.messages
        if after_id is None:
            return messages
        ids = [m.get("id") for m in messages]
        return messages[ids.index(after_id) + 1 :] if after_id in ids else messages

    async def reply_permission(
        self, session_id: str, request_id: str, decision: str, message: str | None = None
    ) -> bool:
        self.permission_replies.append((session_id, request_id, decision))
        return True

    async def list_pending_permissions(self, session_id: str) -> list[dict[str, Any]]:
        return self.pending_permissions.get(session_id, [])

    async def list_pending_forms(self, session_id: str) -> list[dict[str, Any]]:
        return []

    async def stream_events(self) -> AsyncIterator[OpenCodeEvent]:
        """Yield one batch of events per call (simulates separate SSE connections).

        Each connection opens with ``server.connected``, as a real server's does.
        """
        yield OpenCodeEvent(id=None, type="server.connected", data={}, location=None)
        if self._batch_index < len(self._event_batches):
            batch = self._event_batches[self._batch_index]
            self._batch_index += 1
            for event in batch:
                yield event


def _forwarder(
    server: _RecordingServerClient,
    opencode: _FakeOpenCodeClient,
    *,
    opencode_session_id: str = _SESSION,
    bridge_dir: Path | None = None,
) -> fwd_mod.OpenCodeNativeForwarder:
    return fwd_mod.OpenCodeNativeForwarder(
        session_id="conv_1",
        opencode_session_id=opencode_session_id,
        opencode_client=opencode,  # type: ignore[arg-type]
        server_client=server,  # type: ignore[arg-type]
        bridge_dir=bridge_dir,
    )


def _ev(event_type: str, **data: Any) -> OpenCodeEvent:
    data.setdefault("sessionID", _SESSION)
    return OpenCodeEvent(id=None, type=event_type, data=data, location=None)


def _assistant(
    message_id: str, *content: dict[str, Any], completed: bool = True
) -> dict[str, Any]:
    time_info: dict[str, Any] = {"created": 1}
    if completed:
        time_info["completed"] = 2
    return {
        "id": message_id,
        "type": "assistant",
        "agent": "build",
        "model": {"id": "m", "providerID": "p"},
        "content": list(content),
        "time": time_info,
    }


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _live_text_turn(message_id: str, text: str) -> list[OpenCodeEvent]:
    """The live frames for one assistant step that says *text*."""
    return [
        _ev("session.execution.started"),
        _ev(
            "session.step.started",
            assistantMessageID=message_id,
            agent="build",
            model={"id": "m", "providerID": "p"},
            started=1,
        ),
        _ev("session.text.ended", assistantMessageID=message_id, ordinal=0, text=text),
        _ev(
            "session.step.ended",
            assistantMessageID=message_id,
            finish="stop",
            cost=0.0,
            tokens={"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        ),
        _ev("session.execution.succeeded"),
    ]


async def _run(fwd: fwd_mod.OpenCodeNativeForwarder, max_reconnects: int) -> None:
    async def _no_sleep(_s: float) -> None:
        pass

    orig_sleep = fwd_mod.asyncio.sleep
    fwd_mod.asyncio.sleep = _no_sleep  # type: ignore[assignment]
    try:
        await fwd.run(max_reconnects=max_reconnects)
    finally:
        fwd_mod.asyncio.sleep = orig_sleep  # type: ignore[assignment]


def _assistant_texts(server: _RecordingServerClient) -> list[str]:
    return [
        body["data"]["item_data"]["content"][0]["text"]
        for _u, body in server.posts
        if body["type"] == "external_conversation_item"
        and body["data"]["item_data"].get("role") == "assistant"
    ]


async def test_handle_event_no_longer_calls_update_last_event_id() -> None:
    """The SSE ``Last-Event-ID`` resume path stays unused."""
    import inspect

    source = inspect.getsource(fwd_mod)
    assert "update_last_event_id" not in source


async def test_run_seeds_on_initial_connect() -> None:
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    opencode.messages = [_assistant("msg_old", _text("old answer"))]
    fwd = _forwarder(server, opencode)
    await _run(fwd, max_reconnects=0)
    assert fwd.state.mark(fwd._key("text-final", "msg_old", "0")) is False
    assert opencode.after_ids == [None]


async def test_run_catches_up_on_reconnect_posts_gap_content() -> None:
    """msg_1 arrives live; msg_2 lands during the drop and is replayed exactly once."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    msg_1 = _assistant("msg_1", _text("hello"))
    msg_2 = _assistant("msg_2", _text("from gap"))
    opencode.message_snapshots = [[], [msg_1, msg_2]]
    opencode._event_batches = [
        _live_text_turn("msg_1", "hello"),
        _live_text_turn("msg_2", "from gap"),
    ]
    await _run(fwd, max_reconnects=1)
    assert _assistant_texts(server) == ["hello", "from gap"]


async def test_catch_up_passes_cursor_as_after_id() -> None:
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    seeded = [
        {"id": "msg_u", "type": "user", "text": "hi", "time": {"created": 1}},
        _assistant("msg_1", _text("answer")),
        _idle("msg_idle"),
    ]
    opencode.message_snapshots = [seeded, [*seeded, _assistant("msg_2", _text("missed"))]]
    opencode._event_batches = [[], []]
    fwd = _forwarder(server, opencode)
    await _run(fwd, max_reconnects=1)
    assert opencode.after_ids == [None, "msg_idle"]
    assert _assistant_texts(server) == ["missed"]


async def test_catch_up_called_on_reconnect_not_initial_connect() -> None:
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    seed_calls: list[int] = []
    catch_up_calls: list[int] = []

    async def _counting_seed() -> None:
        seed_calls.append(1)

    async def _counting_catch_up() -> None:
        catch_up_calls.append(1)

    fwd.seed_dedupe_from_history = _counting_seed  # type: ignore[method-assign]
    fwd.catch_up_from_history = _counting_catch_up  # type: ignore[method-assign]

    async def _failing_consume(*, prime: Any = None) -> None:
        # Each connection primes on its first frame, then drops.
        await prime()
        raise httpx.ReadError("dropped", request=httpx.Request("GET", "http://x/api/event"))

    fwd._consume_once = _failing_consume  # type: ignore[method-assign]
    await _run(fwd, max_reconnects=2)
    assert len(seed_calls) == 1
    assert len(catch_up_calls) == 2


async def test_reconnect_catches_up_user_text_and_tool_items() -> None:
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    opencode.message_snapshots = [
        [],
        [
            {"id": "msg_u", "type": "user", "text": "run the command", "time": {"created": 1}},
            _assistant(
                "msg_a",
                {
                    "type": "tool",
                    "id": "call_1",
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": "pwd"},
                        "content": [{"type": "text", "text": "/workspace"}],
                    },
                    "time": {"created": 1, "completed": 2},
                },
                _text("done"),
            ),
        ],
    ]
    opencode._event_batches = [[], []]
    await _run(fwd, max_reconnects=1)
    items = [b["data"] for _u, b in server.posts if b["type"] == "external_conversation_item"]
    assert [i["item_type"] for i in items] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert items[0]["item_data"]["role"] == "user"
    assert items[0]["item_data"]["content"][0]["text"] == "run the command"
    assert items[1]["item_data"]["name"] == "shell"
    assert items[2]["item_data"]["output"] == "/workspace"
    assert items[3]["item_data"]["content"][0]["text"] == "done"
    assert items[3]["message_id"] == "opencode:msg_a:text:0"


async def test_catch_up_keeps_cursor_before_unfinished_execution() -> None:
    """An execution with no ``idle`` yet is re-read on the next catch-up."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    opencode.message_snapshots = [
        [],
        [
            _assistant("msg_old", _text("earlier")),
            _idle("msg_idle"),
            _assistant("msg_done", _text("first")),
            _assistant("msg_live", _text("partial"), completed=False),
        ],
    ]
    opencode._event_batches = [[], []]
    await _run(fwd, max_reconnects=1)
    assert fwd._history_cursors[_SESSION] == "msg_idle"


@pytest.mark.parametrize("settled_start", [False, True], ids=["unfinished-reply", "settled-start"])
async def test_catch_up_leaves_an_execution_unfinished_at_startup_to_live_events(
    settled_start: bool,
) -> None:
    """History still running at startup may be a shutdown leftover that never gets an ``idle``."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    leftover = [_assistant("msg_3", _text("partial"), completed=False)]
    if settled_start:
        # The cursor must not slice off the settled start of that execution.
        leftover[:0] = [_user("msg_1", "hello"), _assistant("msg_2", _text("step"))]
    opencode.message_snapshots = [leftover, leftover]
    opencode._event_batches = [[], []]
    await _run(fwd, max_reconnects=1)
    assert _status_edges(server) == []
    assert not fwd._turns[_SESSION].turn_active


async def test_reconnect_does_not_repost_already_seeded_content() -> None:
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    opencode.messages = [_assistant("msg_pre", _text("before disconnect"))]
    fwd = _forwarder(server, opencode)
    opencode._event_batches = [
        _live_text_turn("msg_pre", "before disconnect"),
        _live_text_turn("msg_pre", "before disconnect"),
    ]
    await _run(fwd, max_reconnects=1)
    assert _assistant_texts(server) == []


async def test_fixture_messages_replay_on_catch_up() -> None:
    """The captured ``GET /api/session/{id}/message`` body replays every text once."""
    body = load_messages()
    messages = body["data"]
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    opencode.message_snapshots = [[], messages]
    opencode._event_batches = [[], []]
    fwd = _forwarder(server, opencode)
    await _run(fwd, max_reconnects=1)
    expected = [
        item["text"]
        for message in messages
        if message.get("type") == "assistant"
        for item in message.get("content", [])
        if item.get("type") == "text" and item.get("text")
    ]
    assert _assistant_texts(server) == expected


async def test_catch_up_posts_call_for_running_tool_and_live_success_completes_it() -> None:
    """A tool ``running`` at catch-up gets its call posted; output waits for the live event."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    running_tool = {
        "type": "tool",
        "id": "call_1",
        "name": "shell",
        "state": {"status": "running", "input": {"command": "pwd"}, "metadata": {}},
    }
    opencode.message_snapshots = [[], [_assistant("msg_a", running_tool, completed=False)]]
    opencode._event_batches = [
        [],
        [
            _ev(
                "session.tool.success",
                assistantMessageID="msg_a",
                id="call_1",
                content=[{"type": "text", "text": "/workspace"}],
            )
        ],
    ]
    await _run(fwd, max_reconnects=1)
    items = [b["data"] for _u, b in server.posts if b["type"] == "external_conversation_item"]
    assert [i["item_type"] for i in items] == ["function_call", "function_call_output"]
    assert items[1]["item_data"]["output"] == "/workspace"


async def test_handler_exception_does_not_reconnect_and_continues_batch() -> None:
    """A raising handler is isolated: no reconnect, later events in the batch still post."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    original = fwd_mod._HANDLERS["session.text.ended"]

    async def _boom(self: fwd_mod.OpenCodeNativeForwarder, event: OpenCodeEvent) -> None:
        raise RuntimeError("handler exploded")

    fwd_mod._HANDLERS["session.text.ended"] = _boom
    try:
        opencode._event_batches = [_live_text_turn("msg_1", "hello")]
        await _run(fwd, max_reconnects=0)
    finally:
        fwd_mod._HANDLERS["session.text.ended"] = original

    # The raising handler drops the text, but later events in the same batch
    # (step.ended, execution.succeeded) still land and no reconnect happens.
    assert _assistant_texts(server) == []
    statuses = [
        body["data"]["status"]
        for _u, body in server.posts
        if body["type"] == "external_session_status"
    ]
    assert "idle" in statuses
    assert opencode.after_ids == [None]


async def test_catch_up_skips_streaming_tool() -> None:
    """A tool still ``streaming`` at catch-up posts nothing; the live call lands once."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    streaming_tool = {
        "type": "tool",
        "id": "call_1",
        "name": "shell",
        "state": {"status": "streaming", "input": "pw"},
    }
    opencode.message_snapshots = [[], [_assistant("msg_a", streaming_tool, completed=False)]]
    opencode._event_batches = [
        [],
        [
            _ev(
                "session.tool.input.started",
                assistantMessageID="msg_a",
                id="call_1",
                name="shell",
            ),
            _ev(
                "session.tool.called",
                assistantMessageID="msg_a",
                id="call_1",
                input={"command": "pwd"},
                executed=True,
            ),
        ],
    ]
    await _run(fwd, max_reconnects=1)
    items = [b["data"] for _u, b in server.posts if b["type"] == "external_conversation_item"]
    assert [i["item_type"] for i in items] == ["function_call"]


def _status_edges(server: _RecordingServerClient) -> list[tuple[str, str | None]]:
    return [
        (body["data"]["status"], body["data"].get("response_id"))
        for _u, body in server.posts
        if body["type"] == "external_session_status"
    ]


async def test_turn_that_ends_during_an_outage_is_closed_by_catch_up() -> None:
    """The ``idle`` history message ends the turn, so the next turn opens its own edge."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    first_turn = _live_text_turn("msg_1", "first")
    opencode.message_snapshots = [
        [],
        [
            {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": 1}},
            _assistant("msg_1", _text("first")),
            {"id": "msg_i1", "type": "idle", "outcome": "succeeded", "time": {"created": 3}},
        ],
    ]
    # The stream drops after the step started, before the turn's terminal events.
    opencode._event_batches = [first_turn[:2], _live_text_turn("msg_2", "second")]

    await _run(fwd, max_reconnects=1)

    assert _status_edges(server) == [
        ("running", "msg_1"),
        ("idle", "msg_1"),
        ("running", "msg_2"),
        ("idle", "msg_2"),
    ]
    assert _assistant_texts(server) == ["first", "second"]


async def test_stale_idle_does_not_end_a_newer_turn() -> None:
    """An ``idle`` listed before the active turn's own messages belongs to an older turn."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    opencode.message_snapshots = [
        [],
        [
            _assistant("msg_old", _text("old"), completed=False),
            {"id": "msg_i0", "type": "idle", "outcome": "succeeded", "time": {"created": 2}},
            _assistant("msg_2", _text("still going"), completed=False),
        ],
    ]
    live = _live_text_turn("msg_2", "still going")
    opencode._event_batches = [live[:2], []]

    await _run(fwd, max_reconnects=1)

    assert _status_edges(server) == [("running", "msg_2")]


def _idle(message_id: str, outcome: str = "succeeded") -> dict[str, Any]:
    return {"id": message_id, "type": "idle", "outcome": outcome, "time": {"created": 3}}


def _user(message_id: str, text: str) -> dict[str, Any]:
    return {"id": message_id, "type": "user", "text": text, "time": {"created": 1}}


async def test_catch_up_ends_overlapping_root_turns_when_both_are_idle() -> None:
    """Missed ``idle`` messages in two TUI root sessions end their shared turn once."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    await fwd.seed_dedupe_from_history()
    for event in [
        _ev("session.created", sessionID="ses_new"),
        *_live_text_turn("msg_a", "first")[:2],
        *[
            OpenCodeEvent(
                id=None, type=e.type, data={**e.data, "sessionID": "ses_new"}, location=None
            )
            for e in _live_text_turn("msg_b", "second")[:2]
        ],
    ]:
        await fwd.handle_event(event)
    opencode.messages_by_session = {
        _SESSION: [_assistant("msg_a", _text("first")), _idle("msg_ia")],
        "ses_new": [_assistant("msg_b", _text("second"), completed=False)],
    }

    await fwd.catch_up_from_history()
    assert _status_edges(server) == [("running", "msg_a"), ("running", "msg_a")]

    opencode.messages_by_session["ses_new"] = [
        _assistant("msg_b", _text("second")),
        _idle("msg_ib"),
    ]
    await fwd.catch_up_from_history()
    assert _status_edges(server) == [("running", "msg_a"), ("running", "msg_a"), ("idle", "msg_a")]
    assert _assistant_texts(server) == ["first", "second"]


@pytest.mark.parametrize(
    ("content", "started_edges"),
    [
        ([_text("second")], 2),
        (None, 1),
        ([], 2),
        ([{"type": "reasoning", "text": "thinking"}], 2),
    ],
    ids=["text", "prompt-only", "empty-assistant", "reasoning-only"],
)
async def test_catch_up_keeps_a_root_failure_while_a_root_started_in_the_outage_runs(
    content: list[dict[str, Any]] | None, started_edges: int
) -> None:
    """A root whose execution started unseen overlaps a root that failed after it started."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    await fwd.seed_dedupe_from_history()
    for event in [
        _ev("session.created", sessionID="ses_new"),
        *_live_text_turn("msg_1", "first")[:2],
    ]:
        await fwd.handle_event(event)

    def started(*, completed: bool) -> list[dict[str, Any]]:
        if content is None:
            return [_user("msg_2", "next")]
        return [_assistant("msg_2", *content, completed=completed)]

    opencode.messages_by_session = {
        _SESSION: [_assistant("msg_1", _text("first")), _idle("msg_3", outcome="failed")],
        "ses_new": started(completed=False),
    }

    await fwd.catch_up_from_history()
    assert _status_edges(server) == [("running", "msg_1")] * started_edges

    opencode.messages_by_session["ses_new"] = [*started(completed=True), _idle("msg_4")]
    await fwd.catch_up_from_history()
    assert _status_edges(server) == [("running", "msg_1")] * started_edges + [("failed", "msg_1")]
    statuses = [
        body["data"] for _u, body in server.posts if body["type"] == "external_session_status"
    ]
    assert statuses[-1]["output"] == "OpenCode session ended with an error."


async def test_catch_up_keeps_a_root_failure_while_a_root_runs_in_the_outage() -> None:
    """A root prompted and finished in the outage keeps the turn another root failed open."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    await fwd.seed_dedupe_from_history()
    for event in [
        _ev("session.created", sessionID="ses_new"),
        *_live_text_turn("msg_1", "first")[:2],
    ]:
        await fwd.handle_event(event)
    opencode.messages_by_session = {
        _SESSION: [_assistant("msg_1", _text("first")), _idle("msg_3", outcome="failed")],
        "ses_new": [_user("msg_2", "next"), _assistant("msg_4", _text("second")), _idle("msg_5")],
    }

    await fwd.catch_up_from_history()

    assert _status_edges(server) == [("running", "msg_1")] * 2 + [("failed", "msg_1")]
    assert _assistant_texts(server) == ["first", "second"]


async def test_newest_prompt_sent_during_an_outage_moves_the_web_target(tmp_path: Path) -> None:
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_1",
            server_base_url="http://127.0.0.1:1",
            opencode_session_id=_SESSION,
        ),
    )
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode, bridge_dir=tmp_path)
    await fwd.seed_dedupe_from_history()
    await fwd.handle_event(_ev("session.created", sessionID="ses_new"))
    await fwd.handle_event(
        _ev(
            "session.inbox.enqueued",
            sessionID="ses_new",
            inboxID="msg_u1",
            item={"type": "user", "payload": {"text": "live prompt"}, "delivery": "steer"},
        )
    )
    await fwd.handle_event(_ev("session.inbox.delivered", sessionID="ses_new", inboxID="msg_u1"))

    def web_target() -> str:
        state = read_bridge_state(tmp_path)
        assert state is not None
        return state.opencode_session_id

    def prompts() -> list[str]:
        return [
            body["data"]["item_data"]["content"][0]["text"]
            for _u, body in server.posts
            if body["type"] == "external_conversation_item"
        ]

    assert web_target() == "ses_new"
    opencode.messages_by_session = {
        "ses_new": [_user("msg_u1", "live prompt"), _user("msg_u2", "older gap prompt")],
        _SESSION: [_user("msg_u3", "newest gap prompt")],
    }

    await fwd.catch_up_from_history()
    assert web_target() == _SESSION
    assert prompts() == ["live prompt", "older gap prompt", "newest gap prompt"]

    # A prompt queued in the busy new root before a newer one, then delivered during an outage.
    queued = {"type": "user", "payload": {"text": "queued prompt"}, "delivery": "queue"}
    await fwd.handle_event(
        _ev("session.inbox.enqueued", sessionID="ses_new", inboxID="msg_u4", item=queued)
    )
    for event in _prompt(_SESSION, "msg_u5", "newer prompt"):
        await fwd.handle_event(event)
    opencode.messages_by_session["ses_new"].append(_user("msg_u4", "queued prompt"))
    opencode.messages_by_session[_SESSION].append(_user("msg_u5", "newer prompt"))

    await fwd.catch_up_from_history()
    assert web_target() == _SESSION
    assert prompts()[3:] == ["newer prompt", "queued prompt"]


def _prompt(session_id: str, message_id: str, text: str) -> list[OpenCodeEvent]:
    item = {"type": "user", "payload": {"text": text}, "delivery": "steer"}
    return [
        _ev("session.inbox.enqueued", sessionID=session_id, inboxID=message_id, item=item),
        _ev("session.inbox.delivered", sessionID=session_id, inboxID=message_id),
    ]


def _subagent_tool_calls(count: int) -> list[OpenCodeEvent]:
    """A launch-root sub-agent's tool calls, each adding a dedupe key."""
    return [
        _ev("session.created", sessionID="ses_child", parentID=_SESSION, agent="explore"),
        *[
            _ev("session.tool.called", sessionID="ses_child", id=f"call_{index}", input={})
            for index in range(count)
        ],
    ]


async def test_prompt_keys_evicted_by_a_subagent_do_not_move_the_web_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconnect keeps web prompts on the root prompted last."""
    monkeypatch.setattr(fwd_mod, "_MAX_DEDUPE_KEYS", 4)
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_1", server_base_url="http://127.0.0.1:1", opencode_session_id=_SESSION
        ),
    )
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode, bridge_dir=tmp_path)
    await fwd.seed_dedupe_from_history()
    first_turn = _live_text_turn("msg_02", "one")
    for event in [
        *_prompt(_SESSION, "msg_01", "first"),
        *first_turn[:2],
        *_subagent_tool_calls(4),
        *first_turn[2:],
        _ev("session.created", sessionID="ses_new"),
        *_prompt("ses_new", "msg_04", "second"),
    ]:
        await fwd.handle_event(event)
    assert fwd._key("user", "msg_01") not in fwd.state.seen
    edges_before = _status_edges(server)
    opencode.messages_by_session = {
        _SESSION: [_user("msg_01", "first"), _assistant("msg_02", _text("one")), _idle("msg_03")],
        "ses_new": [_user("msg_04", "second")],
    }

    await fwd.catch_up_from_history()

    state = read_bridge_state(tmp_path)
    assert state is not None
    assert state.opencode_session_id == "ses_new"
    assert _status_edges(server) == edges_before


async def test_a_live_turn_stays_open_after_a_subagent_evicts_an_older_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-read execution whose prompt key aged out does not end the root's live turn."""
    monkeypatch.setattr(fwd_mod, "_MAX_DEDUPE_KEYS", 4)
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    await fwd.seed_dedupe_from_history()
    first_turn = _live_text_turn("msg_02", "one")
    for event in [*_prompt(_SESSION, "msg_01", "first"), *first_turn[:2]]:
        await fwd.handle_event(event)
    # Reconnecting mid-execution keeps the cursor before its prompt.
    opencode.messages_by_session = {
        _SESSION: [_user("msg_01", "first"), _assistant("msg_02", completed=False)]
    }
    await fwd.catch_up_from_history()
    for event in [
        *_subagent_tool_calls(4),
        *first_turn[2:],
        *_prompt(_SESSION, "msg_04", "second"),
        *_live_text_turn("msg_05", "two")[:2],
    ]:
        await fwd.handle_event(event)
    assert fwd._key("user", "msg_01") not in fwd.state.seen
    opencode.messages_by_session = {
        _SESSION: [
            _user("msg_01", "first"),
            _assistant("msg_02", _text("one")),
            _idle("msg_03"),
            _user("msg_04", "second"),
            _assistant("msg_05", completed=False),
        ]
    }

    await fwd.catch_up_from_history()

    assert _status_edges(server) == [
        ("running", "msg_02"),
        ("idle", "msg_02"),
        ("running", "msg_05"),
    ]
    assert fwd._turns[_SESSION].turn_active


@pytest.mark.parametrize("delivery", ["live", "catch-up"])
async def test_failed_web_target_write_is_retried_on_the_next_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_1", server_base_url="http://127.0.0.1:1", opencode_session_id=_SESSION
        ),
    )
    disk_full = False
    real_replace = os.replace

    def _replace(source: str, destination: str) -> None:
        if disk_full:
            raise OSError(28, "No space left on device")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", _replace)
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode, bridge_dir=tmp_path)
    await fwd.seed_dedupe_from_history()
    await fwd.handle_event(_ev("session.created", sessionID="ses_new"))

    def web_target() -> str:
        state = read_bridge_state(tmp_path)
        assert state is not None
        return state.opencode_session_id

    disk_full = True
    if delivery == "live":
        prompt = {"type": "user", "payload": {"text": "new prompt"}, "delivery": "steer"}
        await fwd.handle_event(
            _ev("session.inbox.enqueued", sessionID="ses_new", inboxID="msg_u1", item=prompt)
        )
        await fwd.handle_event(
            _ev("session.inbox.delivered", sessionID="ses_new", inboxID="msg_u1")
        )
    else:
        opencode.messages_by_session = {"ses_new": [_user("msg_u1", "new prompt")]}
        await fwd.catch_up_from_history()
    assert web_target() == _SESSION
    disk_full = False
    await fwd.handle_event(_ev("session.execution.started", sessionID="ses_new"))
    assert web_target() == "ses_new"
    assert [
        body["data"]["item_data"]["content"][0]["text"]
        for _u, body in server.posts
        if body["type"] == "external_conversation_item"
    ] == ["new prompt"]


async def test_failed_root_write_is_retried_on_the_next_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new root is recorded for web Stop even when the first bridge write fails."""
    write_bridge_state(
        tmp_path,
        OpenCodeNativeBridgeState(
            session_id="conv_1", server_base_url="http://127.0.0.1:1", opencode_session_id=_SESSION
        ),
    )
    disk_full = True
    real_replace = os.replace

    def _replace(source: str, destination: str) -> None:
        if disk_full:
            raise OSError(28, "No space left on device")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", _replace)
    fwd = _forwarder(_RecordingServerClient(), _FakeOpenCodeClient(), bridge_dir=tmp_path)

    def recorded_roots() -> tuple[str, ...]:
        state = read_bridge_state(tmp_path)
        assert state is not None
        return state.root_session_ids

    await fwd.handle_event(_ev("session.created", sessionID="ses_new"))
    assert recorded_roots() == ()
    disk_full = False
    await fwd.handle_event(_ev("session.execution.started", sessionID="ses_new"))
    assert recorded_roots() == tuple(sorted((_SESSION, "ses_new")))


async def test_permission_asked_during_an_outage_is_answered_once() -> None:
    """``permission.asked`` is not in history; the pending listing still gets a reply."""
    server, opencode = _RecordingServerClient(), _FakeOpenCodeClient()
    fwd = _forwarder(server, opencode)
    opencode.pending_permissions[_SESSION] = [
        {
            "action": "shell",
            "id": "per_1",
            "resources": ["ls"],
            "sessionID": _SESSION,
            "source": {"id": "call_1", "messageID": "msg_1", "type": "tool"},
        }
    ]

    # Each connection's priming lists it again; it is answered once.
    for _connection in range(2):
        await fwd.replay_pending_requests()
        await asyncio.gather(*fwd._permission_tasks.values())

    # No evaluator is wired, so the reply fails closed.
    assert opencode.permission_replies == [(_SESSION, "per_1", "reject")]
