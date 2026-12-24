"""Unit tests for :func:`_stream_live_events` disconnect / completion cleanup.

Pins the contract that ``finally`` is cleanup-only (presence + nested
subscriber teardown) and that ``data: [DONE]`` is emitted only on
normal stream completion — never during ``aclose`` / ``GeneratorExit``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from omnigent.runtime import session_stream
from omnigent.server import feature_flags, presence, shutdown_state
from omnigent.server.routes.sessions import _stream_live_events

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

    def counting_format_sse(event_type: str, data: dict[str, Any]) -> str:
        encoded.append(event_type)
        return real_format_sse(event_type, data)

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


async def test_a_browser_actions_view_without_its_device_is_encoded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The action is encoded once: viewers who don't own the session share it, and the
    owner's view only swaps in the device."""
    from omnigent.server.routes._sessions import helpers

    encoded: list[str] = []
    real_format_sse = helpers._format_sse

    def counting_format_sse(event_type: str, data: dict[str, Any]) -> str:
        encoded.append(event_type)
        return real_format_sse(event_type, data)

    monkeypatch.setattr(helpers, "_format_sse", counting_format_sse)
    cache = helpers._SharedSseEncodings(max_entries=8, max_chars=1024 * 1024)
    event = {
        "type": "browser.action_request",
        "action_id": "baction_1",
        "action": "type",
        "args": {"text": "x" * 1000},
        "mac_chrome_eligible": True,
        "bound_device": "device-1",
    }

    owner = cache.encode(event, "browser.action_request")
    viewers = {
        cache.encode(event, "browser.action_request", without_bound_device=True) for _ in range(3)
    }

    assert owner == real_format_sse(
        "browser.action_request",
        helpers._SERVER_STREAM_EVENT_ADAPTER.validate_python(event).model_dump(),
    )
    [viewer] = viewers
    assert "device-1" not in viewer and '"bound_device": null' in viewer
    assert cache.encode(event, "browser.action_request") is owner
    assert len(encoded) == 1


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
    assert cache._chars == sum(len(entry[1]) for entry in cache._entries.values()) <= 400


async def test_resumed_stream_replays_missed_events_with_their_session_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flags = feature_flags.resolve_feature_flags(
        {feature_flags.FEATURES_ENV_VAR: "resumable_session_stream"}
    )
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda: flags)
    session_stream._drop_rings()
    first = _stream_live_events(_ConnectedRequest(), SESSION_ID)  # type: ignore[arg-type]
    try:
        assert "session.heartbeat" in await asyncio.wait_for(first.__anext__(), timeout=2.0)
        ready = await asyncio.wait_for(first.__anext__(), timeout=2.0)
    finally:
        await first.aclose()
    assert ready.startswith("event: session.stream_ready\n")
    epoch = json.loads(ready.split("data: ", 1)[1])["epoch"]
    session_stream.publish(SESSION_ID, {"type": "session.heartbeat"})

    second = _stream_live_events(
        _ConnectedRequest(),  # type: ignore[arg-type]
        SESSION_ID,
        resume_epoch=epoch,
        after_seq=0,
    )
    try:
        frames = [await asyncio.wait_for(second.__anext__(), timeout=2.0) for _ in range(3)]
    finally:
        await second.aclose()
        session_stream._drop_rings()
    payloads = [json.loads(frame.split("data: ", 1)[1]) for frame in frames]
    assert "session_seq" not in payloads[0]
    assert (payloads[1]["type"], payloads[1]["resumed"], payloads[1]["session_seq"]) == (
        "session.stream_ready",
        True,
        1,
    )
    assert (payloads[2]["type"], payloads[2]["session_seq"]) == ("session.heartbeat", 1)
