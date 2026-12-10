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

    async def scope(_request: Any, session_id: str, _level: str) -> None:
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
