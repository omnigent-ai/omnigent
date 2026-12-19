"""Unit tests for the activity-observer seam in ``omnigent.server.activity_observer``."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from omnigent.server.activity_observer import (
    ActivityObserver,
    CreateCommentActivity,
    CreateSessionActivity,
    SetSessionPermissionActivity,
    collect_activities,
    get_activity_observer,
    set_activity_observer,
    stash_activity,
)


class _RecordingObserver(ActivityObserver):
    """Records each call so a test can assert which arms fired."""

    def __init__(self) -> None:
        self.created_sessions: list[CreateSessionActivity] = []
        self.comments: list[CreateCommentActivity] = []
        self.permissions: list[SetSessionPermissionActivity] = []
        self.turns: list[tuple[str, str, object, object, dict[str, object]]] = []

    def on_create_session(self, event: CreateSessionActivity) -> None:
        self.created_sessions.append(event)

    def on_create_event(self, event) -> None:
        pass

    def on_turn_completion(self, session_id, evt_type, event, conv, **kwargs) -> None:
        self.turns.append((session_id, evt_type, event, conv, kwargs))

    def on_create_comment(self, event: CreateCommentActivity) -> None:
        self.comments.append(event)

    def on_upload_file(self, event) -> None:
        pass

    def on_run_shell(self, event) -> None:
        pass

    def on_set_session_permission(self, event: SetSessionPermissionActivity) -> None:
        self.permissions.append(event)

    def on_set_session_model(self, event) -> None:
        pass


class _RaisingObserver(_RecordingObserver):
    """Every emit raises; the seam must swallow it."""

    def on_create_session(self, event: CreateSessionActivity) -> None:
        raise RuntimeError("sink is down")

    def on_create_comment(self, event: CreateCommentActivity) -> None:
        raise RuntimeError("sink is down")


@pytest.fixture()
def observer_slot() -> Iterator[None]:
    """Clear the process-wide observer before and after each test."""
    set_activity_observer(None)
    try:
        yield
    finally:
        set_activity_observer(None)


def test_no_observer_is_installed_by_default(observer_slot: None) -> None:
    assert get_activity_observer() is None


def test_stash_without_observer_is_a_noop(observer_slot: None) -> None:
    stash_activity(CreateCommentActivity(session_id="s1", comment_id="c1", http_status=200))


def test_stash_without_collector_dispatches_to_observer(observer_slot: None) -> None:
    observer = _RecordingObserver()
    set_activity_observer(observer)
    event = CreateCommentActivity(session_id="s1", comment_id="c1", http_status=200)

    stash_activity(event)

    assert observer.comments == [event]


def test_collect_activities_defers_emit_until_the_caller_drains(observer_slot: None) -> None:
    observer = _RecordingObserver()
    set_activity_observer(observer)
    event = SetSessionPermissionActivity(session_id="s1", level="read", http_status=200)

    with collect_activities() as pending:
        stash_activity(event)
        assert observer.permissions == []
        assert pending == [event]

    assert observer.permissions == []


def test_observer_error_is_swallowed(observer_slot: None) -> None:
    set_activity_observer(_RaisingObserver())

    stash_activity(CreateSessionActivity(session_id="s1", http_status=201))
    stash_activity(CreateCommentActivity(session_id="s1", comment_id="c1", http_status=200))


def test_turn_completion_handoff_is_a_noop_without_observer(observer_slot: None) -> None:
    from omnigent.server.routes._sessions.helpers import _emit_turn_completion

    class _Store:
        def get_conversation(self, session_id: str) -> None:
            raise AssertionError("no observer means no conversation read")

    import asyncio

    asyncio.run(
        _emit_turn_completion("s1", "response.completed", {}, _Store())  # type: ignore[arg-type]
    )


def test_turn_completion_handoff_passes_timing_to_observer(observer_slot: None) -> None:
    import asyncio

    from omnigent.server.routes._sessions.helpers import _emit_turn_completion

    observer = _RecordingObserver()
    set_activity_observer(observer)

    class _Store:
        def get_conversation(self, session_id: str) -> str:
            return f"conv:{session_id}"

    event = {"type": "response.completed"}
    asyncio.run(
        _emit_turn_completion(
            "s1",
            "response.completed",
            event,
            _Store(),  # type: ignore[arg-type]
            duration_ms=1200,
            time_to_first_token_ms=300,
            tool_call_count=2,
        )
    )

    assert observer.turns == [
        (
            "s1",
            "response.completed",
            event,
            "conv:s1",
            {"duration_ms": 1200, "time_to_first_token_ms": 300, "tool_call_count": 2},
        )
    ]


def test_turn_completion_observer_error_is_swallowed(observer_slot: None) -> None:
    import asyncio

    from omnigent.server.routes._sessions.helpers import _emit_turn_completion

    class _BrokenTurnObserver(_RecordingObserver):
        def on_turn_completion(self, *args, **kwargs) -> None:
            raise ValueError("bad row")

    set_activity_observer(_BrokenTurnObserver())

    class _Store:
        def get_conversation(self, session_id: str) -> None:
            return None

    asyncio.run(
        _emit_turn_completion("s1", "response.failed", {}, _Store())  # type: ignore[arg-type]
    )
