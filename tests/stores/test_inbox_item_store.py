"""Tests for :class:`SqlAlchemyInboxItemStore` against a migrated SQLite database."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import TypeVar

import pytest

from omnigent.stores.inbox_item_store import (
    INBOX_ITEMS_PER_SESSION,
    SERVER_CARD_KEY_PREFIX,
    DuplicateInboxItemError,
    InboxItemTooLargeError,
    InboxSessionCapError,
    MarkReadBatch,
    NewInboxItem,
)
from omnigent.stores.inbox_item_store.sqlalchemy_store import (
    SqlAlchemyInboxItemStore,
)
from omnigent.stores.inbox_item_store.sqlalchemy_store import (
    _resolution_envelope as _resolution_envelope,
)

_SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
_Result = TypeVar("_Result")


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyInboxItemStore:
    return SqlAlchemyInboxItemStore(db_uri)


def _new(dedupe_key: str = "v1:aaa", user_id: str = "alice", **overrides: object) -> NewInboxItem:
    fields = {
        "user_id": user_id,
        "source_session_id": _SESSION,
        "agent_id": "a" * 32,
        "kind": "followup",
        "title": "Ramp up the flag",
        "body_md": "The PR merged yesterday.",
        "links": [{"type": "pr", "ref": "https://github.com/acme/app/pull/7"}],
        "actions": [{"label": "Ramp it up", "prompt": "Ramp up the flag"}],
        "media": [],
        "primary_link": "github.com/acme/app/pull/7",
        "topic": "rampup-flag",
        "dedupe_key": dedupe_key,
    }
    fields.update(overrides)
    return NewInboxItem(**fields)  # type: ignore[arg-type]


def test_create_and_read_back(store: SqlAlchemyInboxItemStore) -> None:
    chart = {"type": "chart", "chart": {"title": "Errors", "x": ["a"], "series": []}}
    result = store.create_with_result(_new(media=[chart]))
    created = result.item

    assert result.replaced_expired is False
    assert (created.status, created.resolution, created.resolution_action) == (
        "unread",
        "none",
        None,
    )
    assert (created.kind, created.feedback_text, created.resolved_at) == ("followup", None, None)
    assert created.actions == [{"label": "Ramp it up", "prompt": "Ramp up the flag"}]
    assert created.links == [{"type": "pr", "ref": "https://github.com/acme/app/pull/7"}]
    assert created.media == [chart]
    assert store.get(created.id, "alice") == created
    assert store.get_by_dedupe_key("alice", "v1:aaa") == created


def test_items_are_scoped_to_their_owner(store: SqlAlchemyInboxItemStore) -> None:
    created = store.create(_new())

    assert store.get(created.id, "bob") is None
    assert store.get_by_dedupe_key("bob", "v1:aaa") is None
    assert store.update(created.id, "bob", status="read", now=10) is None
    assert store.list_for_user("bob") == ([], None)
    for owner, source in [("bob", _SESSION), ("alice", "f" * 32)]:
        assert store.withdraw(created.id, owner, source_session_id=source, now=1) is None
    assert store.get(created.id, "alice") == created


def test_same_key_for_another_owner_is_allowed(store: SqlAlchemyInboxItemStore) -> None:
    store.create(_new())
    store.create(_new(user_id="bob"))


def test_duplicate_key_raises(store: SqlAlchemyInboxItemStore) -> None:
    store.create(_new())

    with pytest.raises(DuplicateInboxItemError):
        store.create(_new())


@pytest.mark.parametrize("status", ["unread", "read"])
def test_withdraw_closes_an_open_item(store: SqlAlchemyInboxItemStore, status: str) -> None:
    item = store.create(_new())
    store.update(item.id, "alice", status=status, now=1)
    expected = replace(item, status="dismissed", resolution="withdrawn", resolved_at=2)
    assert store.withdraw(item.id, "alice", source_session_id=_SESSION, now=2) == (expected, True)
    assert store.get_by_dedupe_key("alice", item.dedupe_key) == expected


def test_session_cap_is_enforced_in_the_insert(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100
    monkeypatch.setattr("omnigent.stores.inbox_item_store.sqlalchemy_store.now_epoch", lambda: now)
    items = [store.create(_new(f"v1:{n}")) for n in range(INBOX_ITEMS_PER_SESSION)]
    with pytest.raises(InboxSessionCapError) as exc:
        store.create(_new(dedupe_key="v1:over"))
    assert exc.value.retry_after_s is None
    # A full session reports a repeat of one of its items as a duplicate, not the cap.
    with pytest.raises(DuplicateInboxItemError):
        store.create(_new(dedupe_key="v1:0"))
    store.create(_new(dedupe_key="v1:other-session", source_session_id="f" * 32))

    store.withdraw(items[0].id, "alice", source_session_id=_SESSION, now=now)
    now += 86_399
    with pytest.raises(InboxSessionCapError) as exc:
        store.create(_new("v1:new"))
    assert exc.value.retry_after_s == 1
    now += 1
    store.create(_new("v1:new"))
    with pytest.raises(InboxSessionCapError) as exc:
        store.create(_new("v1:over"))
    assert exc.value.retry_after_s is None


def test_server_cards_count_toward_but_are_never_refused_by_the_session_cap(
    store: SqlAlchemyInboxItemStore,
) -> None:
    # A long-lived Lead: server notices, then its own cards, ten in all, the own ones done.
    for n in range(3):
        store.create(_new(dedupe_key=f"{SERVER_CARD_KEY_PREFIX}v1:early-{n}"))
    for n in range(INBOX_ITEMS_PER_SESSION - 3):
        item = store.create(_new(dedupe_key=f"v1:{n}"))
        store.update(item.id, "alice", status="done", now=1)

    # Server cards take places, so the session's own next card is refused.
    with pytest.raises(InboxSessionCapError):
        store.create(_new(dedupe_key="v1:over"))
    # A server card still posts, and its duplicate rule still holds.
    notice = store.create(_new(dedupe_key=f"{SERVER_CARD_KEY_PREFIX}v1:notice"))
    assert store.withdraw(notice.id, "alice", source_session_id=_SESSION, now=1) is None
    with pytest.raises(DuplicateInboxItemError):
        store.create(_new(dedupe_key=f"{SERVER_CARD_KEY_PREFIX}v1:notice"))


def test_replacing_an_expired_item_in_a_full_session_reports_the_cap(
    store: SqlAlchemyInboxItemStore,
) -> None:
    expired = store.create(_new(dedupe_key="v1:k", expires_at=1))
    for n in range(INBOX_ITEMS_PER_SESSION - 1):
        store.create(_new(dedupe_key=f"v1:{n}"))

    # The expired item permits a fresh one; the cap, not a duplicate, refuses it.
    with pytest.raises(InboxSessionCapError):
        store.create(_new(dedupe_key="v1:k"), retire_item_id=expired.id)


def test_content_and_answer_are_stored_in_envelopes(store: SqlAlchemyInboxItemStore) -> None:
    """What the agent posted and how the owner answered are plaintext envelopes in the database."""
    from sqlalchemy import text

    from omnigent.db.envelope import ENVELOPE_FORMAT

    created = store.create(_new(title="Private title"))
    with store._engine.connect() as conn:
        content, resolution = conn.execute(
            text("SELECT content, resolution FROM inbox_items")
        ).one()
    assert bytes(content)[:2] == bytes((ENVELOPE_FORMAT, 0x00))
    assert resolution is None

    store.update(created.id, "alice", feedback_text="Private comment", now=1)
    with store._engine.connect() as conn:
        resolution = conn.execute(text("SELECT resolution FROM inbox_items")).scalar_one()
    assert bytes(resolution)[:2] == bytes((ENVELOPE_FORMAT, 0x00))
    read = store.get(created.id, "alice")
    assert read is not None
    assert (read.title, read.feedback_text, read.resolution) == (
        "Private title",
        "Private comment",
        "none",
    )


def test_oversized_text_is_rejected(store: SqlAlchemyInboxItemStore) -> None:
    incompressible = "".join(chr(0x4E00 + (n * 7919) % 20000) for n in range(9000))

    with pytest.raises(InboxItemTooLargeError):
        store.create(_new(body_md=incompressible))
    created = store.create(_new())
    with pytest.raises(InboxItemTooLargeError):
        store.update(created.id, "alice", feedback_text=incompressible, now=1)


def test_create_refreshes_expired_collision_after_stale_preflight(
    store: SqlAlchemyInboxItemStore,
) -> None:
    """A post whose duplicate check missed a newer expired same-key item replaces it."""
    winner = store.create(_new(expires_at=1))

    result = store.create_with_result(_new(source_session_id="b" * 32))
    replacement = result.item

    assert result.replaced_expired is True
    assert replacement.dedupe_key == "v1:aaa"
    retired = store.get(winner.id, "alice")
    assert retired is not None
    assert retired.dedupe_key == f"v1:aaa#{winner.id}"


def test_a_live_replacement_that_wins_the_retry_is_reported_as_a_duplicate(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A competitor retires the expired holder and inserts first; the post sees its item."""
    from sqlalchemy.exc import IntegrityError

    expired = store.create(_new(expires_at=1))
    real_insert = store._insert
    calls = {"n": 0}

    def lose_twice(item: NewInboxItem, retire: str | None) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            # The post's duplicate check missed the expired item.
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        if calls["n"] == 2:
            # A competitor replaced the expired item between the attempts.
            real_insert(_new(source_session_id="c" * 32), expired.id)
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))
        return real_insert(item, retire)

    monkeypatch.setattr(store, "_insert", lose_twice)

    with pytest.raises(DuplicateInboxItemError):
        store.create(_new(source_session_id="b" * 32))
    assert calls["n"] == 2


def test_retiring_an_expired_item_frees_its_key(store: SqlAlchemyInboxItemStore) -> None:
    expired = store.create(_new(expires_at=5))

    result = store.create_with_result(_new(), retire_item_id=expired.id)
    fresh = result.item

    assert result.replaced_expired is True
    retired = store.get(expired.id, "alice")
    assert retired is not None
    assert retired.dedupe_key == f"v1:aaa#{expired.id}"
    assert store.get_by_dedupe_key("alice", "v1:aaa") == fresh
    # A stale hint is not a replacement when no matching key is retired.
    unrelated = store.create_with_result(_new(dedupe_key="v1:other"), retire_item_id=expired.id)
    assert unrelated.replaced_expired is False


def test_list_pages_newest_first_and_filters(store: SqlAlchemyInboxItemStore) -> None:
    items = [store.create(_new(dedupe_key=f"v1:{n}")) for n in range(4)]
    store.update(items[0].id, "alice", status="dismissed", resolution="not_relevant", now=10)
    store.update(items[1].id, "alice", status="read", now=10)
    newest_first = sorted(items, key=lambda i: (i.created_at, i.id), reverse=True)

    first, cursor = store.list_for_user("alice", limit=3)
    second, end = store.list_for_user("alice", after=cursor, limit=3)
    assert [item.id for item in first + second] == [item.id for item in newest_first]
    assert end is None

    open_first, open_cursor = store.list_for_user(
        "alice", statuses=frozenset({"unread", "read"}), limit=2
    )
    open_rest, open_end = store.list_for_user(
        "alice", statuses=frozenset({"unread", "read"}), after=open_cursor, limit=2
    )
    expected_open = [item.id for item in newest_first if item.id != items[0].id]
    assert [item.id for item in open_first + open_rest] == expected_open
    assert open_end is None
    assert store.list_for_user("alice", created_after=items[0].created_at + 3600) == ([], None)


def test_list_keeps_an_item_once_when_its_status_moves_between_the_reads(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each status is a separate read; a status change in between must not duplicate."""
    items = [store.create(_new(dedupe_key=f"v1:{n}")) for n in range(3)]
    newest, moving, oldest = sorted(items, key=lambda i: (i.created_at, i.id), reverse=True)
    store.update(moving.id, "alice", status="read", now=10)
    page = store._page
    unread_ids: set[str] = set()

    def reread_after_the_status_moves(session: object, user_id: str, **kwargs: object) -> list:
        rows = page(session, user_id, **kwargs)  # type: ignore[arg-type]
        if kwargs["status"] == "read":
            # Another writer reopens the item after the ``read`` page was taken.
            SqlAlchemyInboxItemStore(
                store._engine.url.render_as_string(hide_password=False)
            ).update(moving.id, "alice", status="unread", now=20)
        elif kwargs["status"] == "unread":
            # A repeatable-read transaction may still see the previous status.
            unread_ids.update(row.id for row in rows)
        return rows

    monkeypatch.setattr(store, "_page", reread_after_the_status_moves)

    listed, end, unread_count = store.list_for_user_with_unread_count(
        "alice", statuses=frozenset({"unread", "read"}), limit=3
    )
    assert [item.id for item in listed] == [newest.id, moving.id, oldest.id]
    assert end is None
    assert unread_count == len(unread_ids)
    reopened = store.get(moving.id, "alice")
    assert reopened is not None and reopened.status == "unread"


def test_unread_count_is_bounded(store: SqlAlchemyInboxItemStore) -> None:
    for n in range(3):
        store.create(_new(dedupe_key=f"v1:{n}"))

    assert store.count_unread("alice", limit=100) == 3
    assert store.count_unread("alice", limit=2) == 2


def _status(store: SqlAlchemyInboxItemStore, item_id: str, user_id: str = "alice") -> str:
    item = store.get(item_id, user_id)
    assert item is not None
    return item.status


def _ticking_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each created item its own second, so newest-first order is creation order."""
    ticks = iter(range(1_000, 2_000))
    monkeypatch.setattr(
        "omnigent.stores.inbox_item_store.sqlalchemy_store.now_epoch", lambda: next(ticks)
    )


def _mark_all(
    store: SqlAlchemyInboxItemStore, user_id: str, *, agent_id: str | None = None, limit: int
) -> list[list[str]]:
    """Run batches until the cursor runs out; each batch's marked ids, in order."""
    batches: list[list[str]] = []
    cursor = None
    for _ in range(20):
        batch = store.mark_read_batch(user_id, agent_id=agent_id, after=cursor, limit=limit)
        batches.append(batch.ids)
        cursor = batch.next_cursor
        if cursor is None:
            return batches
    raise AssertionError("mark_read_batch kept returning a cursor")


def test_mark_read_batches_are_bounded_and_newest_first(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ticking_clock(monkeypatch)
    ids = [store.create(_new(dedupe_key=f"v1:{n}")).id for n in range(5)]

    batches = _mark_all(store, "alice", limit=2)

    assert batches == [[ids[4], ids[3]], [ids[2], ids[1]], [ids[0]]]
    assert store.count_unread("alice", limit=100) == 0
    assert store.mark_read_batch("alice", limit=2) == MarkReadBatch([], None, None)


def test_mark_read_batches_reach_a_sparse_agent_match(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ticking_clock(monkeypatch)
    oldest = store.create(_new(dedupe_key="v1:old", agent_id="b" * 32))
    for n in range(4):
        store.create(_new(dedupe_key=f"v1:{n}"))

    # Each batch reads two unread items; only the last one holds agent b's item.
    assert _mark_all(store, "alice", agent_id="b" * 32, limit=2) == [[], [], [oldest.id]]
    assert _status(store, oldest.id) == "read"
    assert store.count_unread("alice", limit=100) == 4


def test_mark_read_batch_changes_only_the_owners_unread_items(
    store: SqlAlchemyInboxItemStore,
) -> None:
    first = store.create(_new(dedupe_key="v1:first"))
    dismissed = store.create(_new(dedupe_key="v1:dismissed"))
    store.update(dismissed.id, "alice", status="dismissed", resolution="not_now", now=100)
    bobs = store.create(_new(dedupe_key="v1:bob", user_id="bob"))

    assert store.mark_read_batch("alice", limit=10) == MarkReadBatch([first.id], None, None)
    # A resolved item stays closed, and another owner's item is untouched.
    assert _status(store, dismissed.id) == "dismissed"
    assert _status(store, bobs.id, "bob") == "unread"


def test_dismiss_batch_closes_every_open_item_with_not_now(
    store: SqlAlchemyInboxItemStore,
) -> None:
    unread = store.create(_new(dedupe_key="v1:unread"))
    read = store.create(_new(dedupe_key="v1:read"))
    store.update(read.id, "alice", status="read", now=100)
    acted = store.create(_new(dedupe_key="v1:acted"))
    store.update(
        acted.id, "alice", status="done", resolution="action_taken", resolution_action=1, now=101
    )
    # Feedback saved on an open item (a feedback-only PATCH) must survive the
    # dismissal, like the single-item update preserves it.
    feedback = store.create(_new(dedupe_key="v1:feedback"))
    store.update(feedback.id, "alice", feedback_text="check the staging logs first", now=102)
    bobs = store.create(_new(dedupe_key="v1:bob", user_id="bob"))

    # Dismiss mode runs exactly one bounded page read and one batch UPDATE on
    # the table, however many feedback values the page carries.
    from tests._helpers.statements import recorded_statements

    with recorded_statements(engines=[store._engine]) as captured:
        batch = store.mark_read_batch("alice", limit=10, dismiss=True, now=200)
    marked, next_cursor = batch.ids, batch.next_cursor

    # Exactly one page SELECT and one batch UPDATE. Matched in full, lowercased:
    # bound-parameter rendering differs per dialect (positional "?" vs
    # "%(name)s"), and truncating at the first parenthesis would cut the batch
    # UPDATE's CASE off on psycopg.
    normalized = [" ".join(statement.split()).lower() for statement in captured]
    page_reads = [s for s in normalized if s.startswith("select inbox_items.id")]
    batch_updates = [s for s in normalized if s.startswith("update inbox_items") and "case" in s]
    assert len(page_reads) == 1, page_reads
    assert len(batch_updates) == 1, batch_updates
    assert "status=" in batch_updates[0] and "resolution=" in batch_updates[0]

    # Every open item at the read closes with the no-reason dismissal.
    # Expected lists are compared as sets: the ids are random, so their order
    # is not part of the contract.
    assert sorted(marked) == sorted([unread.id, read.id, feedback.id])
    assert next_cursor is None
    for item_id in (unread.id, read.id):
        got = store.get(item_id, "alice")
        assert got is not None
        assert (got.status, got.resolution) == ("dismissed", "not_now")
    feedback_back = store.get(feedback.id, "alice")
    assert feedback_back is not None
    assert (
        feedback_back.status,
        feedback_back.resolution,
        feedback_back.feedback_text,
        feedback_back.resolved_at,
    ) == ("dismissed", "not_now", "check the staging logs first", 200)
    acted_back = store.get(acted.id, "alice")
    assert acted_back is not None
    assert (
        acted_back.status,
        acted_back.resolution,
        acted_back.resolution_action,
        acted_back.resolved_at,
    ) == ("done", "action_taken", 1, 101)
    assert _status(store, bobs.id, "bob") == "unread"

    # A response accepted after the batch commits wins over the dismissal.
    answered = store.update(unread.id, "alice", resolution="useful", now=300)
    assert answered is not None
    assert (answered.status, answered.resolution) == ("dismissed", "useful")


def test_dismiss_batch_agent_filter_cursor_and_limit(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ticking_clock(monkeypatch)
    agent = "b" * 32
    # Mixed open and closed items from both agents, interleaved so the keyset
    # walk spans several pages of one item each.
    theirs = [store.create(_new(dedupe_key=f"v1:o{n}", agent_id=agent)) for n in range(3)]
    other_agent_item = store.create(_new(dedupe_key="v1:other", agent_id="c" * 32))
    read_open = store.create(_new(dedupe_key="v1:read-open", agent_id=agent))
    store.update(read_open.id, "alice", status="read", now=100)
    closed = store.create(_new(dedupe_key="v1:closed", agent_id=agent))
    # A resolution the batch would never write, so overwriting it would fail.
    store.update(closed.id, "alice", status="dismissed", resolution="useful", now=101)

    # One closable row per batch; the cursor walks over the other agent's
    # item and the already-closed item without touching either. The
    # read-open item closes like the unread ones, on the next page.
    batch = store.mark_read_batch(
        "alice", agent_id=agent, after=None, limit=1, dismiss=True, now=200
    )
    marked, cursor = batch.ids, batch.next_cursor
    assert marked == []
    assert cursor is not None
    expected = [[read_open.id], [], [theirs[2].id], [theirs[1].id], [theirs[0].id]]
    for wanted, tick in zip(expected, (201, 202, 203, 204, 205), strict=True):
        batch = store.mark_read_batch(
            "alice", agent_id=agent, after=cursor, limit=1, dismiss=True, now=tick
        )
        marked, cursor = batch.ids, batch.next_cursor
        assert marked == wanted
    assert cursor is None
    for item in theirs:
        got = store.get(item.id, "alice")
        assert got is not None
        assert (got.status, got.resolution) == ("dismissed", "not_now")
    # The read-open item was closed too, with the same no-reason dismissal.
    read_open_back = store.get(read_open.id, "alice")
    assert read_open_back is not None
    assert (read_open_back.status, read_open_back.resolution) == ("dismissed", "not_now")
    # The already-closed item keeps its earlier, distinct resolution...
    closed_back = store.get(closed.id, "alice")
    assert closed_back is not None
    assert (closed_back.status, closed_back.resolution) == ("dismissed", "useful")
    # ...and the other agent's open item is untouched.
    assert _status(store, other_agent_item.id) == "unread"


def test_dismiss_batch_newer_than_bounds_and_first_cursor(
    store: SqlAlchemyInboxItemStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ticking_clock(monkeypatch)
    agent = "b" * 32
    items = [store.create(_new(dedupe_key=f"v1:n{n}", agent_id=agent)) for n in range(4)]

    # The walk starts at the newest: the reply names the newest scanned row as
    # the pass's first position.
    batch = store.mark_read_batch("alice", agent_id=agent, after=None, limit=10, dismiss=True)
    assert batch.first_cursor == (items[3].created_at, items[3].id)
    assert sorted(batch.ids) == sorted(item.id for item in items)

    # Reset the items (resolution "none" reopens a resolved item) and bound
    # the walk below the second-newest: only the two strictly newer rows are
    # covered.
    for item in items:
        store.update(item.id, "alice", status="unread", resolution="none", now=300)

    bounded = store.mark_read_batch(
        "alice",
        agent_id=agent,
        after=None,
        limit=10,
        dismiss=True,
        newer_than=(items[1].created_at, items[1].id),
    )
    assert sorted(bounded.ids) == sorted([items[2].id, items[3].id])
    # Items at or below the bound are untouched, the bound row included.
    assert _status(store, items[0].id) == "unread"
    assert _status(store, items[1].id) == "unread"

    # A continuation page carries both bounds: only the rows strictly older
    # than `after` and strictly newer than `newer_than` are covered, and a
    # resumed walk reports no first_cursor.
    for item in items:
        store.update(item.id, "alice", status="unread", resolution="none", now=400)
    combined = store.mark_read_batch(
        "alice",
        agent_id=agent,
        after=(items[2].created_at, items[2].id),
        limit=10,
        dismiss=True,
        newer_than=(items[0].created_at, items[0].id),
    )
    assert combined.ids == [items[1].id]
    assert combined.next_cursor is None
    assert combined.first_cursor is None


def test_update_records_the_answer_and_when_it_was_given(
    store: SqlAlchemyInboxItemStore,
) -> None:
    created = store.create(_new())

    read = store.update(created.id, "alice", status="read", now=100)
    assert read is not None and (read.status, read.resolved_at) == ("read", None)

    acted = store.update(
        created.id,
        "alice",
        status="done",
        resolution="action_taken",
        resolution_action=0,
        feedback_text="thanks",
        now=200,
    )
    assert acted is not None
    assert (acted.status, acted.resolution, acted.resolution_action) == ("done", "action_taken", 0)
    assert (acted.resolved_at, acted.feedback_text) == (200, "thanks")
    assert store.get(created.id, "alice") == acted
    assert store.withdraw(created.id, "alice", source_session_id=_SESSION, now=201) == (
        acted,
        False,
    )
    # An answer received after a replacement preflight still owns its key.
    with pytest.raises(DuplicateInboxItemError):
        store.create(_new(), retire_item_id=created.id)

    # Reopening clears the action but keeps the comment; a late read mark changes nothing.
    reopened = store.update(created.id, "alice", status="read", resolution="none", now=300)
    assert reopened is not None
    assert (reopened.status, reopened.resolution, reopened.resolution_action) == (
        "read",
        "none",
        None,
    )
    assert (reopened.feedback_text, reopened.resolved_at) == ("thanks", 200)
    dismissed = store.update(
        created.id, "alice", status="dismissed", resolution="not_now", now=400
    )
    assert dismissed is not None and dismissed.resolved_at == 400
    late_read = store.update(created.id, "alice", status="read", now=500)
    assert late_read is not None and (late_read.status, late_read.resolution) == (
        "dismissed",
        "not_now",
    )


def _seed_mysql_plan_rows(store: SqlAlchemyInboxItemStore, *, per_second: int = 10) -> None:
    """Seed 10,000 rows for one owner, ``per_second`` to a second, alternating unread and read."""
    from sqlalchemy import insert

    from omnigent.db.db_models import SqlInboxItem

    rows = [
        {
            "workspace_id": 0,
            "id": f"{index:032x}",
            "user_id": "plan-owner",
            "source_session_id": f"{index // 10:032x}",
            "agent_id": "a" * 32,
            "dedupe_key": f"v1:{index}",
            "status": 1 + index % 2,
            "content": {
                "kind": "info",
                "title": "t",
                "body_md": "b",
                "links": [],
                "actions": [],
                "topic": "t",
                "primary_link": None,
                "media": [],
            },
            "resolution": None,
            "created_at": index // per_second,
        }
        for index in range(10_000)
    ]
    with store._engine.begin() as connection:
        connection.execute(insert(SqlInboxItem), rows)
        connection.exec_driver_sql("ANALYZE TABLE inbox_items").all()


def _explained_reads(
    store: SqlAlchemyInboxItemStore, call: Callable[[], _Result]
) -> tuple[_Result, list[str]]:
    """Run ``call``; return its result and the EXPLAIN ANALYZE plan of each Inbox read it made."""
    from sqlalchemy import event

    plans: list[str] = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT inbox_items."):
            plans.append(
                conn.exec_driver_sql("EXPLAIN ANALYZE " + statement, parameters).scalar_one()
            )

    event.listen(store._engine, "before_cursor_execute", explain)
    try:
        result = call()
    finally:
        event.remove(store._engine, "before_cursor_execute", explain)
    return result, plans


def _assert_one_bounded_read(plans: list[str]) -> None:
    # One page query per call; a prefix that stopped matching would skip the check.
    assert len(plans) == 1, plans
    for plan in plans:
        # Rows each step actually read; the planner's estimates are not bounded.
        examined = [int(n) for n in re.findall(r"actual time=[\d.]+\.\.[\d.]+ rows=(\d+)", plan)]
        assert max(examined) <= 200, plan


# 2,000 items to a second put many entries on both sides of a cursor inside that second.
_ITEMS_PER_SECOND = pytest.mark.parametrize("per_second", [10, 2_000])


@_ITEMS_PER_SECOND
def test_mysql_deep_pages_seek_to_the_cursor(
    store: SqlAlchemyInboxItemStore, per_second: int
) -> None:
    if store._engine.dialect.name != "mysql":
        pytest.skip("MySQL execution-plan regression")
    _seed_mysql_plan_rows(store, per_second=per_second)
    after = (5005 // per_second, f"{5005:032x}")

    for statuses in (None, frozenset({"unread"})):
        (page, _), plans = _explained_reads(
            store,
            partial(store.list_for_user, "plan-owner", statuses=statuses, after=after, limit=50),
        )
        assert len(page) == 50
        _assert_one_bounded_read(plans)


@_ITEMS_PER_SECOND
@pytest.mark.parametrize(
    ("dismiss", "newer_than_index"),
    [(False, None), (True, None), (True, 4995)],
    ids=["mark-read", "dismiss", "dismiss-bounded"],
)
def test_mysql_sparse_agent_batch_reads_one_bounded_page(
    store: SqlAlchemyInboxItemStore,
    per_second: int,
    dismiss: bool,
    newer_than_index: int | None,
) -> None:
    if store._engine.dialect.name != "mysql":
        pytest.skip("MySQL execution-plan regression")
    _seed_mysql_plan_rows(store, per_second=per_second)
    if dismiss:
        # Close a slice of the cursor's neighbourhood, so the dismiss walk
        # must skip closed rows between open ones.
        from omnigent.db.db_models import SqlInboxItem
        from omnigent.db.enum_codecs import encode_inbox_item_status

        closed_ids = [f"{index:032x}" for index in range(5000, 5004)]
        with store._engine.begin() as connection:
            for item_id in closed_ids:
                connection.execute(
                    SqlInboxItem.__table__.update()
                    .where(SqlInboxItem.id == item_id)
                    .values(status=encode_inbox_item_status("dismissed"), resolution=None)
                )

    # No seeded row belongs to agent b, so the batch matches nothing and must
    # still stop after one bounded read of the owner's range; the bounded
    # case covers the combined after + newer_than slice in one read.
    newer_than = (
        (newer_than_index // per_second, f"{newer_than_index:032x}")
        if newer_than_index is not None
        else None
    )
    batch, plans = _explained_reads(
        store,
        partial(
            store.mark_read_batch,
            "plan-owner",
            agent_id="b" * 32,
            after=(5005 // per_second, f"{5005:032x}"),
            limit=50,
            dismiss=dismiss,
            newer_than=newer_than,
        ),
    )
    assert batch.ids == []
    if newer_than_index is None:
        assert batch.next_cursor is not None
    # One bounded read over the immutable owner/creation index: a sparse page
    # costs more batches, never a longer scan.
    _assert_one_bounded_read(plans)


@pytest.mark.parametrize("unread", [0, 1, 499, 500, 501, 1050])
def test_count_unread_page_boundaries_and_isolation(
    store: SqlAlchemyInboxItemStore, unread: int
) -> None:
    from sqlalchemy import insert

    from omnigent.db.db_models import SqlInboxItem, current_workspace_id, workspace_scope
    from omnigent.db.enum_codecs import encode_inbox_item_status
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    def check(user_id: str, limit: int, expected: int) -> None:
        with serving_features(set()) as active:
            legacy = store.count_unread(user_id, limit=limit)
            active.add(Feature.BOUNDED_STORE_READS_P2)
            bounded = store.count_unread(user_id, limit=limit)
        assert bounded == legacy == expected, (current_workspace_id(), user_id, limit)

    if unread == 0:
        check("alice", 1050, 0)

    ws = current_workspace_id()

    def row(index: int, status: str = "unread", owner: str = "alice", workspace: int = ws):
        return {
            "workspace_id": workspace,
            "user_id": owner,
            "id": f"{index:032x}",
            "source_session_id": f"{index // INBOX_ITEMS_PER_SESSION:032x}",
            "agent_id": "a" * 32,
            "dedupe_key": f"v1:{index}",
            "content": {},
            "status": encode_inbox_item_status(status),
            "created_at": 1_700_000_000 + index % 3,
        }

    rows = [row(index * 2) for index in range(unread)]
    rows.extend(
        [
            row(1, "read"),
            row(3, "dismissed"),
            row(5, owner="bob"),
            row(0, workspace=ws + 1),
            row(2, workspace=ws + 1),
        ]
    )
    with store._engine.begin() as connection:
        connection.execute(insert(SqlInboxItem), rows)

    for limit in sorted({0, max(0, unread - 1), unread, unread + 1, 499, 500, 501, 1051}):
        check("alice", limit, min(unread, limit))
    check("bob", 1051, 1)
    with workspace_scope(ws + 1):
        check("alice", 1051, 2)
        check("bob", 1051, 0)


def test_count_unread_legacy_sql_budget(store: SqlAlchemyInboxItemStore) -> None:
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    store.create(_new())
    with serving_features(set()), recorded_statements(engines=[store._engine]) as statements:
        assert store.count_unread("alice", limit=1050) == 1

    sql = [" ".join(stmt.upper().split()) for stmt in statements]
    (query,) = [stmt for stmt in sql if not stmt.startswith("PRAGMA ")]
    assert re.match(r"SELECT COUNT\(\*\).* FROM \(SELECT INBOX_ITEMS\.ID\b", query), query
    assert " LIMIT " in query and "FORCE INDEX" not in query


def test_count_unread_page_plans_and_single_connection_pool(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event, insert
    from sqlalchemy.dialects import mysql

    from omnigent.db.db_models import SqlInboxItem
    from omnigent.db.enum_codecs import encode_inbox_item_status
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.inbox_item_store import sqlalchemy_store
    from tests._helpers.import_host_harness import serving_features

    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    try:
        monkeypatch.setattr(
            sqlalchemy_store, "get_or_create_engine", lambda *args, **kwargs: engine
        )
        store = SqlAlchemyInboxItemStore(db_uri)
        with engine.begin() as connection:
            connection.execute(
                insert(SqlInboxItem).values(
                    user_id="alice",
                    agent_id="a" * 32,
                    source_session_id=_SESSION,
                    content={},
                    created_at=100,
                    status=encode_inbox_item_status("unread"),
                ),
                [{"id": f"{index:032x}", "dedupe_key": f"v1:{index}"} for index in range(1051)],
            )

        events = []
        reads = []

        @event.listens_for(engine, "before_cursor_execute")
        def capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                mysql_sql = str(context.compiled.statement.compile(dialect=mysql.dialect()))
                reads.append((statement, parameters, mysql_sql))

        event.listen(engine, "checkout", lambda *args: events.append("out"))
        event.listen(engine, "checkin", lambda *args: events.append("in"))
        with serving_features(set()) as active, shared_read_scope():
            legacy = store.count_unread("alice", limit=1050)
            assert events == ["out"]
            (legacy_read,) = reads
            assert "FORCE INDEX" not in legacy_read[2]
            reads.clear()
            active.add(Feature.BOUNDED_STORE_READS_P2)
            assert store.count_unread("alice", limit=1050) == legacy == 1050
            pages = reads.copy()
            if engine.dialect.name == "cockroachdb":
                assert events == ["out"]
                assert store.count_unread("alice", limit=1) == 1
            else:
                assert events == ["out", "in"] * 2
                assert store.count_unread("alice", limit=1) == 1
        assert events == (
            ["out", "in"] if engine.dialect.name == "cockroachdb" else ["out", "in"] * 3
        )

        index_name = "ix_inbox_items_user_status_created"
        if engine.dialect.name == "cockroachdb":
            assert len(pages) == 1
        else:
            assert len(pages) == 3
            for statement, parameters, mysql_sql in pages:
                assert f"FORCE INDEX ({index_name})" in mysql_sql
                if engine.dialect.name == "sqlite":
                    assert "FORCE INDEX" not in statement
                    with engine.connect() as connection:
                        plan = connection.exec_driver_sql(
                            "EXPLAIN QUERY PLAN " + statement, parameters
                        )
                        details = [row[3] for row in plan]
                    assert any(index_name in step for step in details), details
                    assert not any("TEMP B-TREE" in step.upper() for step in details), details
    finally:
        engine.dispose()


def test_count_unread_d1_multipage_bind_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64
    import json
    import sqlite3
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy import create_engine
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db.db_models import current_workspace_id
    from omnigent.db.enum_codecs import encode_inbox_item_status
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.inbox_item_store import sqlalchemy_store
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        backing.execute("CREATE TABLE inbox_items (workspace_id, user_id, status, created_at, id)")
        backing.executemany(
            "INSERT INTO inbox_items VALUES (?, 'alice', ?, 100, ?)",
            [
                (
                    current_workspace_id(),
                    encode_inbox_item_status("unread"),
                    base64.b64encode(index.to_bytes(16)).decode("ascii"),
                )
                for index in range(607)
            ],
        )
        page_sizes = []

        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sql = body["sql"]
            params = body.get("params") or []
            assert len(params) <= 100, sql
            operation = sql.lstrip().split()[0].upper()
            if operation in _TXN_KEYWORDS:
                return httpx.Response(200, json=_d1_response([], []))
            cursor = backing.execute(sql, params)
            columns = [column[0] for column in cursor.description or ()]
            rows = cursor.fetchall()
            if operation == "SELECT" and "inbox_items" in sql:
                page_sizes.append(len(rows))
            return httpx.Response(200, json=_d1_response(columns, rows))

        router.post(f"{_D1_BASE}/raw").mock(side_effect=handle)
        uri = "cloudflare_d1://acct:token@db"
        engine = create_engine(uri)
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            monkeypatch.setattr(
                sqlalchemy_store, "get_or_create_engine", lambda *args, **kwargs: engine
            )
            store = SqlAlchemyInboxItemStore(uri)
            for limit, expected, expected_pages in [
                (500, 500, [500]),
                (600, 600, [1]),
                (700, 607, [1]),
            ]:
                page_sizes.clear()
                with serving_features(set()) as active:
                    legacy = store.count_unread("alice", limit=limit)
                    assert page_sizes == [1]
                    page_sizes.clear()
                    active.add(Feature.BOUNDED_STORE_READS_P2)
                    assert store.count_unread("alice", limit=limit) == legacy == expected
                    assert page_sizes == expected_pages
        finally:
            engine.dispose()
