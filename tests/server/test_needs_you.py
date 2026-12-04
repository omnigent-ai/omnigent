"""Needs you's fixed rules: group order, longest wait first, the cap, and the response shape."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

import pytest

from omnigent.server import needs_you
from omnigent.server.needs_you import (
    APPROVAL,
    BLOCKED,
    DECISION,
    FLAGGED,
    REMINDER,
    UNREACHABLE,
    NeedsYouInputs,
    NeedsYouItem,
    NeedsYouPage,
    ProjectRef,
    SourceRead,
    collect_needs_you,
)


def _item(kind: str, waiting_since: int, name: str, **changes: object) -> NeedsYouItem:
    fields: dict[str, object] = {
        "id": f"{kind}:{name}",
        "kind": kind,
        "title": name,
        "where": None,
        "waiting_since": waiting_since,
        "href": "/c/s",
        "project": None,
    }
    fields.update(changes)
    return NeedsYouItem(**fields)  # type: ignore[arg-type]


def _inputs() -> NeedsYouInputs:
    return cast(NeedsYouInputs, None)


def _reader(read: SourceRead) -> Callable[[NeedsYouInputs], SourceRead]:
    def reader(_inputs: NeedsYouInputs) -> SourceRead:
        return read

    return reader


def _reading(monkeypatch: pytest.MonkeyPatch, *reads: SourceRead) -> None:
    monkeypatch.setattr(needs_you, "SOURCE_READERS", tuple(_reader(read) for read in reads))


def test_decisions_and_approvals_come_first_then_blocked_each_oldest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reading(
        monkeypatch,
        SourceRead([_item(BLOCKED, 100, "reply")]),
        SourceRead([_item(DECISION, 400, "late decision"), _item(APPROVAL, 300, "approval")]),
        SourceRead([_item(DECISION, 200, "early decision")]),
    )

    page = collect_needs_you(_inputs(), limit=50)

    assert [item.title for item in page.items] == [
        "early decision",
        "approval",
        "late decision",
        "reply",
    ]


def test_watched_projects_lead_their_group_before_the_longest_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unwatched = _item(DECISION, 100, "unwatched")
    watched = _item(DECISION, 500, "watched", watched=True)
    _reading(monkeypatch, SourceRead([unwatched, watched]))

    page = collect_needs_you(_inputs(), limit=50)

    assert [item.title for item in page.items] == ["watched", "unwatched"]


def test_the_cap_cuts_the_list_and_says_more_follow(monkeypatch: pytest.MonkeyPatch) -> None:
    _reading(monkeypatch, SourceRead([_item(APPROVAL, n, f"a{n}") for n in range(3)]))

    page = collect_needs_you(_inputs(), limit=2)

    assert [item.title for item in page.items] == ["a0", "a1"]
    assert page.has_more is True
    assert page.is_complete is True


def test_an_incomplete_source_marks_the_whole_list_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reading(monkeypatch, SourceRead([], complete=True), SourceRead([], complete=False))

    page = collect_needs_you(_inputs(), limit=50)

    assert page.items == []
    assert page.has_more is False
    assert page.is_complete is False


def test_the_response_is_items_has_more_and_is_complete() -> None:
    item = NeedsYouItem(
        id="decision:p:t:7",
        kind=DECISION,
        title="Answer the question on Fix the login",
        where="Board · Fix the login",
        waiting_since=1_700_000_000,
        href="/projects/p?ticket=t",
        project=ProjectRef("p", "Board", "factory"),
        refs={"ticket_id": "t", "session_id": "s"},
    )

    page = NeedsYouPage(items=[item], has_more=True, is_complete=False)

    assert page.view() == {
        "items": [
            {
                "id": "decision:p:t:7",
                "kind": "decision",
                "title": "Answer the question on Fix the login",
                "where": "Board · Fix the login",
                "waiting_since": 1_700_000_000,
                "why": None,
                "href": "/projects/p?ticket=t",
                "project": {"id": "p", "name": "Board", "board": "factory"},
                "refs": {"ticket_id": "t", "session_id": "s"},
            }
        ],
        "has_more": True,
        "is_complete": False,
    }


def test_the_flag_source_is_a_placeholder_that_returns_nothing() -> None:
    # A stub is replaced when its source is built; reminders and unreachable read the mailbox.
    assert needs_you.read_flagged in needs_you.SOURCE_READERS
    assert needs_you.read_flagged(_inputs()).items == []
    assert needs_you.read_reminders in needs_you.SOURCE_READERS
    assert needs_you.read_unreachable in needs_you.SOURCE_READERS
    assert needs_you.GROUP_OF_KIND[REMINDER] == needs_you.GROUP_OF_KIND[FLAGGED]
    assert needs_you.GROUP_OF_KIND[UNREACHABLE] == needs_you.GROUP_OF_KIND[FLAGGED]
