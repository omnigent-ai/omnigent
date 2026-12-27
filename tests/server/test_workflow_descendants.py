"""Workflow descendant walks retain start order within the family cap."""

from __future__ import annotations

from itertools import pairwise

import pytest

from omnigent.entities import Conversation
from omnigent.server import workflows


def _session(session_id: str) -> Conversation:
    return Conversation(id=session_id, created_at=0, updated_at=0, root_conversation_id=session_id)


@pytest.mark.parametrize(
    ("direct_ids", "started_ids", "expected"),
    [
        ([], {"unreachable": ["child"]}, []),
        (["first", "second"], {}, ["first", "second"]),
        (
            ["first", "second"],
            {"first": ["child", "sibling"], "child": ["leaf"]},
            ["first", "child", "leaf", "sibling", "second"],
        ),
        (
            ["first", "second", "first"],
            {"first": ["shared", "first"], "second": ["shared"], "shared": ["first"]},
            ["first", "shared", "second"],
        ),
    ],
    ids=["empty", "roots", "preorder", "duplicates-and-cycles"],
)
def test_sessions_below_keeps_first_visit_order(
    direct_ids: list[str], started_ids: dict[str, list[str]], expected: list[str]
) -> None:
    direct = [_session(session_id) for session_id in direct_ids]
    started = {
        session_id: [_session(child_id) for child_id in child_ids]
        for session_id, child_ids in started_ids.items()
    }

    assert workflows._sessions_below(direct, started) == expected


@pytest.mark.parametrize("limit", [0, 1, 2, 3, 4, 5])
def test_sessions_below_cap_counts_only_unique_ids(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr(workflows, "MAX_SESSION_FAMILY_MEMBERS", limit)
    direct = [_session(session_id) for session_id in ["first", "fourth", "second"]]
    started = {
        "first": [_session(session_id) for session_id in ["first", "second", "third"]],
        "second": [_session("first")],
    }

    expected = ["first", "second", "third", "fourth"][:limit]
    assert workflows._sessions_below(direct, started) == expected


@pytest.mark.parametrize("count", [25, 50, 100])
@pytest.mark.parametrize("shape", ["wide", "deep"])
def test_sessions_below_duplicate_checks_scale_linearly(count: int, shape: str) -> None:
    class CountingSessionId(str):
        comparisons = 0
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            type(self).comparisons += 1
            return super().__eq__(other)

    sessions = [_session(CountingSessionId(f"{number:032x}")) for number in range(count)]
    if shape == "deep":
        direct = sessions[:1]
        started = {parent.id: [child] for parent, child in pairwise(sessions)}
    else:
        direct = sessions
        started = {}

    result = workflows._sessions_below(direct, started)
    comparisons = CountingSessionId.comparisons

    assert result == [session.id for session in sessions]
    assert comparisons <= count
