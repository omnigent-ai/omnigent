"""The enumerated values a space frame may report, and the shapes they take."""

from __future__ import annotations

import pytest

from omnigent.spaces.frame_errors import (
    FRAME_ERROR_DETAILS,
    ReportRateLimiter,
    frame_error_fields,
)
from omnigent.stores.space_store import InvalidInput


def test_every_category_is_listed_with_its_details() -> None:
    assert set(FRAME_ERROR_DETAILS) == {
        "script_error",
        "policy_blocked",
        "rpc_failed",
        "revision_changed",
        "connect_timeout",
        "consent_declined",
        "protocol_violations",
    }
    assert FRAME_ERROR_DETAILS["connect_timeout"] == frozenset()


@pytest.mark.parametrize(
    ("category", "detail"),
    [
        ("script_error", "ReferenceError"),
        ("policy_blocked", "base-uri"),
        ("rpc_failed", "PERMISSION_DENIED"),
        ("rpc_failed", "other"),
        ("revision_changed", "REVISION_CHANGED"),
        ("consent_declined", "sessions_read"),
        ("consent_declined", "tickets_read"),
        ("protocol_violations", "protocol_violations"),
    ],
)
def test_an_enumerated_category_and_detail_are_accepted(category: str, detail: str) -> None:
    assert frame_error_fields({"category": category, "detail": detail}) == (category, detail)


def test_a_category_without_details_is_accepted_alone() -> None:
    assert frame_error_fields({"category": "connect_timeout"}) == ("connect_timeout", None)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"category": "unknown"},
        {"category": "script_error", "detail": "Oops"},
        {"category": "rpc_failed", "detail": "SOMETHING_NEW"},
        {"category": "policy_blocked", "detail": "https://example.com/x.js"},
        {"category": "connect_timeout", "detail": None},
        {"category": "connect_timeout", "detail": ""},
        {"category": "consent_declined", "detail": "sessions_read", "stack": "at x"},
    ],
)
def test_anything_else_is_invalid_input(body: dict) -> None:
    with pytest.raises(InvalidInput):
        frame_error_fields(body)


def test_a_viewer_gets_their_reports_in_each_window_and_no_more() -> None:
    limiter = ReportRateLimiter(max_reports=2, window_s=60, max_viewers=10)

    assert [limiter.allow("alice", 0.0), limiter.allow("alice", 1.0)] == [True, True]
    assert limiter.allow("alice", 2.0) is False
    # A report from another window is counted from its own time.
    assert limiter.allow("alice", 61.5) is True


def test_a_full_table_refuses_a_new_viewer_but_not_a_tracked_one() -> None:
    limiter = ReportRateLimiter(max_reports=2, window_s=60, max_viewers=2)

    assert limiter.allow("alice", 0.0) is True
    assert limiter.allow("bob", 0.0) is True
    # Both are busy within the window, so a third viewer is refused, however often.
    assert limiter.allow("carol", 1.0) is False
    assert limiter.allow("carol", 2.0) is False
    # The tracked viewers keep their own limit.
    assert limiter.allow("alice", 3.0) is True
    assert limiter.allow("alice", 4.0) is False


def test_a_full_table_admits_a_new_viewer_once_the_others_are_idle() -> None:
    limiter = ReportRateLimiter(max_reports=1, window_s=60, max_viewers=2)

    assert limiter.allow("alice", 0.0) is True
    assert limiter.allow("bob", 0.0) is True
    # Both reports are older than the window, so their viewers are forgotten.
    assert limiter.allow("carol", 120.0) is True
