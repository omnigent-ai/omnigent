"""Unit tests for :func:`_stream_live_events` disconnect / completion cleanup.

Pins the contract that ``finally`` is cleanup-only (presence + nested
subscriber teardown) and that ``data: [DONE]`` is emitted only on
normal stream completion — never during ``aclose`` / ``GeneratorExit``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import session_stream
from omnigent.server import presence, shutdown_state
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes.sessions import _format_sse, _stream_live_events

pytestmark = pytest.mark.asyncio

SESSION_ID = "conv_stream_live_aclose"
USER_ID = "alice@example.com"


class _ConnectedRequest:
    """Minimal request stand-in: client stays connected."""

    async def is_disconnected(self) -> bool:
        return False


@pytest.fixture(autouse=True)
def _reset_presence_and_subscribers() -> Any:
    """Isolate module-global presence + session_stream state per test."""
    presence.reset_for_tests()
    shutdown_state.reset_for_tests()
    session_stream._subscribers.clear()
    yield
    presence.reset_for_tests()
    shutdown_state.reset_for_tests()
    session_stream._subscribers.clear()


async def test_aclose_cleans_presence_and_subscribers_without_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client ``aclose`` must not raise, and must tear down presence + slots.

    Regression: yielding ``[DONE]`` from the generator ``finally`` during
    ``aclose`` raised ``RuntimeError: async generator ignored GeneratorExit``,
    which could skip or obscure cleanup.
    """
    monkeypatch.setattr(presence, "_LEAVE_GRACE_S", 0.05)

    gen = _stream_live_events(
        _ConnectedRequest(),  # type: ignore[arg-type]
        SESSION_ID,
        viewer_user_id=USER_ID,
        viewer_idle=False,
        presence_root_id=SESSION_ID,
    )
    # Ready heartbeat proves the subscribe slot is registered before aclose.
    first = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
    assert "session.heartbeat" in first
    assert SESSION_ID in session_stream._subscribers
    assert [v["user_id"] for v in presence.snapshot(SESSION_ID, SESSION_ID)["viewers"]] == [
        USER_ID
    ]

    # Direct close — the path StreamingResponse takes on client disconnect.
    await gen.aclose()

    assert SESSION_ID not in session_stream._subscribers, (
        "subscribe finally must drop the subscriber slot on aclose"
    )
    # Disconnect schedules leave after grace; wait past the shrunken window.
    for _ in range(50):
        if presence.snapshot(SESSION_ID, SESSION_ID)["viewers"] == []:
            break
        await asyncio.sleep(0.02)
    assert presence.snapshot(SESSION_ID, SESSION_ID)["viewers"] == [], (
        "presence.disconnect in finally must clear the viewer after grace"
    )


async def test_server_shutdown_ends_stream_without_done_for_browser_reconnect() -> None:
    gen = _stream_live_events(
        _ConnectedRequest(),  # type: ignore[arg-type]
        SESSION_ID,
    )
    assert "session.heartbeat" in await asyncio.wait_for(gen.__anext__(), timeout=2.0)
    assert SESSION_ID in session_stream._subscribers

    shutdown_state.mark_server_shutting_down()
    session_stream.shutdown_all()
    assert [frame async for frame in gen] == []
    assert SESSION_ID not in session_stream._subscribers


async def test_normal_completion_emits_done_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscribe end-of-stream still yields ``[DONE]`` then cleans up."""
    monkeypatch.setattr(presence, "_LEAVE_GRACE_S", 0.05)

    gen = _stream_live_events(
        _ConnectedRequest(),  # type: ignore[arg-type]
        SESSION_ID,
        viewer_user_id=USER_ID,
        viewer_idle=False,
        presence_root_id=SESSION_ID,
    )
    first = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
    assert "session.heartbeat" in first
    assert SESSION_ID in session_stream._subscribers

    session_stream.close(SESSION_ID)
    chunks: list[str] = []
    async for chunk in gen:
        chunks.append(chunk)

    assert chunks[-1] == "data: [DONE]\n\n", (
        f"normal completion must emit [DONE]; got trailing {chunks[-1]!r}"
    )
    assert SESSION_ID not in session_stream._subscribers
    for _ in range(50):
        if presence.snapshot(SESSION_ID, SESSION_ID)["viewers"] == []:
            break
        await asyncio.sleep(0.02)
    assert presence.snapshot(SESSION_ID, SESSION_ID)["viewers"] == []


async def test_shared_sse_encodings_encode_a_published_event_once_for_all_viewers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Viewers of one published event share its wire string; another event object encodes anew."""
    from omnigent.server.routes._sessions import helpers

    encoded: list[str] = []
    real_format_sse = helpers._format_sse

    def counting_format_sse(
        event_type: str, data: dict[str, Any], event_id: str | None = None
    ) -> str:
        encoded.append(event_type)
        return real_format_sse(event_type, data, event_id)

    monkeypatch.setattr(helpers, "_format_sse", counting_format_sse)
    cache = helpers._SharedSseEncodings(max_entries=8, max_chars=1024 * 1024)
    event = {"type": "response.output_text.delta", "delta": "Hello"}

    first = cache.encode(event, "response.output_text.delta")
    again = cache.encode(event, "response.output_text.delta")
    # An equal event published separately is its own object: encoded again.
    other = cache.encode(dict(event), "response.output_text.delta")

    assert (
        first
        == again
        == other
        == real_format_sse(
            "response.output_text.delta",
            helpers._SERVER_STREAM_EVENT_ADAPTER.validate_python(event).model_dump(),
        )
    )
    assert len(encoded) == 2

    # A positioned event carries its id in the shared string; another id encodes anew.
    positioned = cache.encode(event, "response.output_text.delta", "abc-7")
    assert cache.encode(event, "response.output_text.delta", "abc-7") == positioned
    assert "\nid: abc-7\n" in positioned
    assert cache.encode(event, "response.output_text.delta", "abc-8") != positioned
    assert len(encoded) == 4


async def test_shared_sse_encodings_stay_within_their_bounds() -> None:
    """Oldest entries go first past either bound; an over-size event is encoded but not kept."""
    from omnigent.server.routes._sessions import helpers

    cache = helpers._SharedSseEncodings(max_entries=2, max_chars=400)
    events = [{"type": "response.output_text.delta", "delta": f"d{i}"} for i in range(3)]
    for event in events:
        cache.encode(event, "response.output_text.delta")
    assert [entry[0] for entry in cache._entries.values()] == events[1:]

    big = {"type": "response.output_text.delta", "delta": "x" * 1000}
    wire = cache.encode(big, "response.output_text.delta")
    assert "x" * 1000 in wire
    assert all(entry[0] is not big for entry in cache._entries.values())
    assert cache._chars == sum(len(entry[2]) for entry in cache._entries.values()) <= 400


def _frame_id(frame: str) -> str | None:
    """The SSE ``id:`` of one frame, or ``None`` when it has none."""
    ids = [line[len("id: ") :] for line in frame.splitlines() if line.startswith("id: ")]
    assert len(ids) <= 1, frame
    return ids[0] if ids else None


async def test_format_sse_sends_an_id_line_only_when_given_one() -> None:
    """The ``id:`` sits between ``event:`` and ``data:``; without an id the frame is unchanged."""
    assert _format_sse("session.status", {"a": 1}) == 'event: session.status\ndata: {"a": 1}\n\n'
    assert (
        _format_sse("session.status", {"a": 1}, "abc-7")
        == 'event: session.status\nid: abc-7\ndata: {"a": 1}\n\n'
    )


async def test_frames_carry_stream_positions_except_snapshot_and_viewer_scoped_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The ready heartbeat carries the joining position and each published event its own.
    Snapshot-on-connect frames and child-session summaries carry none, so the summary
    the route withholds from a viewer who can't read that child leaves no hole.
    """

    async def scope(_request: Any, session_id: str, _level: str, **_kwargs: Any) -> None:
        if session_id == "conv_hidden_child":
            raise OmnigentError("no such session", code=ErrorCode.NOT_FOUND)

    async def snapshot() -> list[dict[str, Any]]:
        return [
            {
                "type": "session.changed_files.invalidated",
                "session_id": SESSION_ID,
                "environment_id": "default",
            }
        ]

    def child_update(child_id: str) -> dict[str, Any]:
        return {
            "type": "session.child_session.updated",
            "conversation_id": SESSION_ID,
            "child_session_id": child_id,
            "child": {"id": child_id, "status": "idle"},
        }

    monkeypatch.setattr(session_helpers, "require_session_scope", scope)
    gen = _stream_live_events(_ConnectedRequest(), SESSION_ID, snapshot)  # type: ignore[arg-type]
    try:
        ready = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert ready.startswith("event: session.heartbeat\n")
        token, _, joined = (_frame_id(ready) or "").rpartition("-")
        assert token and joined == "0"
        snapshot_frame = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert "session.changed_files.invalidated" in snapshot_frame
        assert _frame_id(snapshot_frame) is None

        status = {"type": "session.status", "conversation_id": SESSION_ID, "status": "idle"}
        session_stream.publish(SESSION_ID, status)
        session_stream.publish(SESSION_ID, child_update("conv_hidden_child"))
        session_stream.publish(SESSION_ID, child_update("conv_visible_child"))
        session_stream.publish(SESSION_ID, status)
        frames = [await asyncio.wait_for(gen.__anext__(), timeout=2.0) for _ in range(3)]
    finally:
        await gen.aclose()

    assert frames[0].startswith("event: session.status\n")
    assert _frame_id(frames[0]) == f"{token}-1"
    assert "conv_visible_child" in frames[1]
    assert _frame_id(frames[1]) is None
    assert frames[2].startswith("event: session.status\n")
    assert _frame_id(frames[2]) == f"{token}-2", "the withheld summary must not take a position"


class _ViewerRequest(_ConnectedRequest):
    """A connected viewer that can or can't read the hidden child session."""

    def __init__(self, *, reads_hidden_child: bool) -> None:
        self.reads_hidden_child = reads_hidden_child


async def test_two_viewers_share_one_encoding_of_each_positioned_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Two viewers of one conversation get each published event as the same frame, ``id:``
    included, and the event is encoded once, not once per viewer. A child summary only one
    of them may read reaches only that one, with no ``id:``, and holes neither sequence.
    """

    async def scope(request: Any, session_id: str, _level: str, **_kwargs: Any) -> None:
        if session_id == "conv_hidden_child" and not request.reads_hidden_child:
            raise OmnigentError("no such session", code=ErrorCode.NOT_FOUND)

    encoded: list[str] = []
    real_format_sse = session_helpers._format_sse

    def counting_format_sse(
        event_type: str, data: dict[str, Any], event_id: str | None = None
    ) -> str:
        encoded.append(event_type)
        return real_format_sse(event_type, data, event_id)

    monkeypatch.setattr(session_helpers, "require_session_scope", scope)
    monkeypatch.setattr(session_helpers, "_format_sse", counting_format_sse)
    owner = _stream_live_events(_ViewerRequest(reads_hidden_child=True), SESSION_ID)  # type: ignore[arg-type]
    other = _stream_live_events(_ViewerRequest(reads_hidden_child=False), SESSION_ID)  # type: ignore[arg-type]
    try:
        readies = [await asyncio.wait_for(gen.__anext__(), timeout=2.0) for gen in (owner, other)]
        tokens = {(_frame_id(ready) or "").rpartition("-")[0] for ready in readies}
        assert len(tokens) == 1 and "" not in tokens, readies
        (token,) = tokens

        first = {"type": "session.status", "conversation_id": SESSION_ID, "status": "running"}
        second = {"type": "session.status", "conversation_id": SESSION_ID, "status": "idle"}
        encoded.clear()
        session_stream.publish(SESSION_ID, first)
        session_stream.publish(
            SESSION_ID,
            {
                "type": "session.child_session.updated",
                "conversation_id": SESSION_ID,
                "child_session_id": "conv_hidden_child",
                "child": {"id": "conv_hidden_child", "status": "idle"},
            },
        )
        session_stream.publish(SESSION_ID, second)
        owner_frames = [await asyncio.wait_for(owner.__anext__(), timeout=2.0) for _ in range(3)]
        other_frames = [await asyncio.wait_for(other.__anext__(), timeout=2.0) for _ in range(2)]
    finally:
        await owner.aclose()
        await other.aclose()

    assert [_frame_id(f) for f in owner_frames] == [f"{token}-1", None, f"{token}-2"]
    assert "conv_hidden_child" in owner_frames[1]
    assert [_frame_id(f) for f in other_frames] == [f"{token}-1", f"{token}-2"]
    assert all("conv_hidden_child" not in f for f in other_frames)
    # The same string, not just an equal one: the second viewer reused the first's encoding.
    assert other_frames[0] is owner_frames[0]
    assert other_frames[1] is owner_frames[2]
    assert '"status": "running"' in owner_frames[0] and '"status": "idle"' in owner_frames[2]
    assert encoded.count("session.status") == 2, encoded
    assert encoded.count("session.child_session.updated") == 1, encoded
