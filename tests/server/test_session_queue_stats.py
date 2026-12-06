"""Turn time, waiting time and input counters behind ``queue_stats``."""

import time
from uuid import uuid4

import pytest

from omnigent.server import session_queue_stats as stats


@pytest.fixture
def session_id():
    session = uuid4().hex
    yield session
    stats.forget(session)


def test_an_unknown_session_has_no_utilization(session_id: str) -> None:
    assert stats.utilization(session_id, now=1000.0) is None


@pytest.mark.parametrize(
    ("busy", "waiting", "expected"),
    [
        # (start, end) offsets into the 10-minute window ending at t=1300.
        ([], [], ("idle", 0.0, 0.0)),
        ([(1200, 1250)], [], ("ok", 50.0, 0.0)),
        # Five busy minutes are half the window, not yet busy.
        ([(1000, 1300)], [], ("ok", 300.0, 0.0)),
        ([(700, 1149)], [], ("ok", 449.0, 0.0)),
        # Busy from 75% of the window, 7.5 minutes.
        ([(700, 1150)], [], ("busy", 450.0, 0.0)),
        ([(700, 1300)], [], ("busy", 600.0, 0.0)),
        # A short wait while busy isn't falling behind.
        ([(1200, 1300)], [(1250, 1280)], ("ok", 100.0, 30.0)),
        # Waiting while idle doesn't count as falling behind.
        ([(1200, 1220)], [(1230, 1290)], ("ok", 20.0, 0.0)),
        # Time before the window is left out.
        ([(200, 710)], [], ("ok", 10.0, 0.0)),
    ],
    ids=[
        "idle",
        "light",
        "five-minutes",
        "just-under-75",
        "75-percent",
        "whole-window",
        "short-wait",
        "waited-idle",
        "old-turn",
    ],
)
def test_utilization_state_follows_turn_and_waiting_time(
    session_id: str,
    busy: list[tuple[float, float]],
    waiting: list[tuple[float, float]],
    expected: tuple[str, float, float],
) -> None:
    stats.record_status(session_id, "idle", now=0.0)
    for start, end in busy:
        stats.record_status(session_id, "running", now=start)
        stats.record_status(session_id, "idle", now=end)
    for start, end in waiting:
        stats.record_queue_depth(session_id, 2, now=start)
        stats.record_queue_depth(session_id, 0, now=end)
    state, busy_s, queued_s = expected
    assert stats.utilization(session_id, now=1300.0) == {
        "busy_5m_s": busy_s,
        "queued_while_busy_5m_s": queued_s,
        "queued_for_s": 0.0,
        "utilization_state": state,
    }


def test_a_turn_still_running_counts_up_to_now(session_id: str) -> None:
    stats.record_status(session_id, "running", now=700.0)
    stats.record_status(session_id, "waiting", now=1100.0)
    stats.record_queue_depth(session_id, 1, now=1250.0)
    assert stats.utilization(session_id, now=1300.0) == {
        "busy_5m_s": 600.0,
        "queued_while_busy_5m_s": 50.0,
        "queued_for_s": 50.0,
        "utilization_state": "busy",
    }


@pytest.mark.parametrize(
    ("depths", "working", "expected"),
    [
        # (time, depth) reports up to t=1300; the session ran from t=600.
        ([(700, 1)], True, ("over", 600.0)),
        ([(701, 3)], True, ("busy", 599.0)),
        # Five minutes of waiting is no longer over.
        ([(1000, 1)], True, ("busy", 300.0)),
        # The queue emptied in between, so the wait starts again.
        ([(650, 1), (1000, 0), (1050, 2)], True, ("busy", 250.0)),
        # Messages waited 10 minutes, but the session isn't working now.
        ([(650, 1)], False, ("busy", 650.0)),
    ],
    ids=[
        "ten-minutes-while-working",
        "just-under",
        "five-minutes",
        "queue-emptied",
        "not-working-now",
    ],
)
def test_over_means_messages_waited_ten_minutes_without_a_break_while_working(
    session_id: str,
    depths: list[tuple[float, int]],
    working: bool,
    expected: tuple[str, float],
) -> None:
    stats.record_status(session_id, "running", now=600.0)
    for at, depth in depths:
        stats.record_queue_depth(session_id, depth, now=at)
    if not working:
        stats.record_status(session_id, "idle", now=1250.0)
    result = stats.utilization(session_id, now=1300.0) or {}
    assert (result["utilization_state"], result["queued_for_s"]) == expected


def test_counts_keep_15_minutes_per_class(session_id: str) -> None:
    stats.record(session_id, "person", "arrived", now=100.0)
    stats.record(session_id, "person", "arrived", now=950.0)
    stats.record(session_id, "person", "refused", now=960.0)
    stats.record(session_id, "automatic", "merged", now=970.0)
    counts = stats.counts(session_id, now=1010.0)
    assert counts["person"] == {
        "arrived_15m": 1,
        "taken_15m": 0,
        "merged_15m": 0,
        "dropped_15m": 0,
        "refused_15m": 1,
    }
    assert counts["automatic"]["merged_15m"] == 1
    assert counts["peer"] == dict.fromkeys(
        ("arrived_15m", "taken_15m", "merged_15m", "dropped_15m", "refused_15m"), 0
    )


def test_input_waiting_in_either_queue_counts_once(session_id: str) -> None:
    stats.record_status(session_id, "running", now=1000.0)
    stats.record_queue_depth(session_id, 1, source="saved", now=1200.0)
    stats.record_queue_depth(session_id, 2, source="pending", now=1220.0)
    stats.record_queue_depth(session_id, 0, source="saved", now=1240.0)
    stats.record_queue_depth(session_id, 0, source="pending", now=1260.0)
    assert stats.utilization(session_id, now=1300.0)["queued_while_busy_5m_s"] == 60.0  # type: ignore[index]


def test_the_pending_index_reports_its_depth_after_each_change(session_id: str) -> None:
    from omnigent.runtime import pending_inputs

    seen: list[tuple[str, int]] = []
    pending_inputs.set_depth_listener(
        lambda conversation, queued: seen.append((conversation, queued))
    )
    try:
        first = pending_inputs.record(session_id, [{"type": "input_text", "text": "one"}])
        pending_inputs.record(session_id, [{"type": "input_text", "text": "two"}])
        pending_inputs.resolve(session_id, first)
    finally:
        pending_inputs.set_depth_listener(None)
        pending_inputs.reset_for_tests()
    assert seen == [(session_id, 1), (session_id, 2), (session_id, 1)]


def test_the_pending_index_reports_each_message_it_drops(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import pending_inputs

    monkeypatch.setattr(pending_inputs, "_MAX_ENTRIES_PER_CONVERSATION", 1)
    dropped: list[tuple[str, bool, str]] = []
    pending_inputs.set_drop_listener(lambda *drop: dropped.append(drop))
    try:
        pending_inputs.record(session_id, [{"type": "input_text", "text": "one"}])
        pending_inputs.record(session_id, [{"type": "input_text", "text": "two"}])
    finally:
        pending_inputs.set_drop_listener(None)
        pending_inputs.reset_for_tests()
    assert dropped == [(session_id, False, "over_cap")]


def test_a_plain_read_reports_entries_its_expiry_dropped(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import pending_inputs

    clock = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock[0])
    dropped: list[tuple[str, bool, str]] = []
    pending_inputs.set_drop_listener(lambda *drop: dropped.append(drop))
    try:
        pending_inputs.record(session_id, [{"type": "input_text", "text": "old"}])
        clock[0] += pending_inputs._TTL_S + 1
        assert pending_inputs.outstanding(session_id) == []
        assert dropped == [(session_id, False, "expired")]
        # Reported once: a later read finds nothing new to report.
        pending_inputs.snapshot_for(session_id)
        assert len(dropped) == 1
    finally:
        pending_inputs.set_drop_listener(None)
        pending_inputs.reset_for_tests()


def test_an_expiry_swept_by_a_plain_read_reports_the_new_depth(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the session would read as having messages waiting after they expired."""
    from omnigent.runtime import pending_inputs

    clock = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock[0])
    stats.install()
    try:
        stats.record_status(session_id, "running", now=time.time() - 60)
        pending_inputs.record(session_id, [{"type": "input_text", "text": "old"}])
        assert stats.queue_depth(session_id) == 1
        clock[0] += pending_inputs._TTL_S + 1
        assert pending_inputs.has_pending(session_id) is False
        assert stats.queue_depth(session_id) == 0
        assert (stats.utilization(session_id) or {})["queued_for_s"] == 0.0
    finally:
        pending_inputs.set_depth_listener(None)
        pending_inputs.set_drop_listener(None)
        pending_inputs.reset_for_tests()


def test_runner_buffered_messages_clear_when_the_turn_ends(session_id: str) -> None:
    stats.record_status(session_id, "running", now=1000.0)
    stats.note_buffered(session_id, "ann", from_peer=False)
    stats.note_buffered(session_id, "ann", from_peer=True)
    assert stats.buffered(session_id) == [("ann", False), ("ann", True)]
    stats.record_status(session_id, "waiting", now=1010.0)
    assert len(stats.buffered(session_id)) == 2
    stats.record_status(session_id, "idle", now=1020.0)
    assert stats.buffered(session_id) == []


def test_a_chained_turn_takes_what_was_buffered_and_waiting(session_id: str) -> None:
    """A non-native runner chains turns with no idle edge; each turn start settles the rest."""
    stats.record_status(session_id, "running", now=1000.0)
    for _ in range(3):
        stats.note_buffered(session_id, "ann", from_peer=False)
    stats.note_timer_sent(session_id, "task_1", native=False)
    stats.turn_started(session_id)
    assert stats.buffered(session_id) == []
    assert not stats.timer_waiting(session_id, "task_1")
    for _ in range(3):
        stats.note_buffered(session_id, "ann", from_peer=False)
    assert len(stats.buffered(session_id)) == 3


def test_a_running_edge_for_a_new_turn_settles_buffered_messages(session_id: str) -> None:
    """The status edge naming the next turn's response clears what that turn took in."""
    from omnigent.server.routes import sessions as sessions_module

    try:
        sessions_module._publish_status(session_id, "running", response_id="resp_1")
        stats.note_buffered(session_id, "ann", from_peer=False)
        sessions_module._publish_status(session_id, "running", response_id="resp_1")
        assert len(stats.buffered(session_id)) == 1
        sessions_module._publish_status(session_id, "running", response_id="resp_2")
        assert stats.buffered(session_id) == []
    finally:
        sessions_module._session_active_response_cache.pop(session_id, None)
        sessions_module._session_status_cache.pop(session_id, None)


def test_a_native_sessions_waiting_prompt_clears_when_its_transcript_shows_input(
    session_id: str,
) -> None:
    """A native runner starts a turn as the prompt reaches the terminal, before it's read."""
    stats.record_status(session_id, "running", now=1000.0)
    stats.note_timer_sent(session_id, "task_1", native=True)
    stats.turn_started(session_id)
    assert stats.timer_waiting(session_id, "task_1")
    stats.input_taken(session_id)
    assert not stats.timer_waiting(session_id, "task_1")
