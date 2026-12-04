"""The queue line an agent gets while other messages wait for it."""

import pytest

from omnigent.runtime.queue_notice import queue_note, wait_text


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0 s"), (40, "40 s"), (59.9, "59 s"), (60, "1 min"), (540, "9 min"), (-3, "0 s")],
)
def test_waits_read_in_seconds_under_a_minute_then_whole_minutes(
    seconds: float, expected: str
) -> None:
    assert wait_text(seconds) == expected


def _note(**overrides: object) -> str | None:
    values: dict[str, object] = {
        "state": "busy",
        "waiting": 3,
        "oldest_wait_s": 125.0,
        "busy_s": 240.0,
        "queued_while_busy_s": 0.0,
        "window_s": 300.0,
    }
    values.update(overrides)
    return queue_note(**values)  # type: ignore[arg-type]


def test_a_busy_session_hears_what_waits_and_how_busy_it_has_been() -> None:
    assert _note() == (
        "Queue: 3 waiting, the oldest for 2 min. You've been busy 80% of the last 5 minutes."
    )
    assert _note(oldest_wait_s=None, busy_s=300.4) == (
        "Queue: 3 waiting. You've been busy 100% of the last 5 minutes."
    )


def test_an_overloaded_session_is_pointed_at_the_guidance() -> None:
    assert _note(state="over", waiting=17, oldest_wait_s=660.0, queued_while_busy_s=200.0) == (
        "You're falling behind: 17 waiting, the oldest for 11 min, and messages have waited "
        "while you worked for 3 of the last 5 minutes. "
        'See "When you fall behind" in your instructions.'
    )
    # Under a minute of waiting still reads as at least one.
    assert "worked for 1 of the last 5" in (_note(state="over", queued_while_busy_s=31.0) or "")


def test_a_people_cap_follows_the_state_line_or_stands_alone() -> None:
    assert _note(state="over", people_limit=(20, 20), queued_while_busy_s=90.0) == (
        "You're falling behind: 3 waiting, the oldest for 2 min, and messages have waited "
        'while you worked for 1 of the last 5 minutes. See "When you fall behind" in your '
        "instructions. Messages from people are at the limit (20 of 20). "
        "New ones are refused until you catch up."
    )
    assert _note(state=None, waiting=10, people_limit=(10, 10), one_person=True) == (
        "One person's messages are at the limit (10 of 10). "
        "Their new ones are refused until you catch up."
    )


@pytest.mark.parametrize(
    "overrides",
    [{"waiting": 0}, {"waiting": 0, "state": "over"}, {"state": None}],
    ids=["nothing-else-waits", "caught-up-after-a-backlog", "calm"],
)
def test_no_line_when_nothing_waits_or_the_session_keeps_up(overrides: dict[str, object]) -> None:
    assert _note(**overrides) is None
