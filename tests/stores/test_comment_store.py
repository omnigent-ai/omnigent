"""Tests for :class:`SqlAlchemyCommentStore`.

Exercises all public CRUD methods against a real SQLite database
(migrations applied via :func:`get_or_create_engine`), following the
same pattern used by :mod:`tests.stores.test_artifact_store`.

The ``db_uri`` fixture in the root conftest creates a fresh per-test
SQLite file and tears it down automatically.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.db.db_models import workspace_scope
from omnigent.entities.comment import Comment, CommentsFingerprint
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyCommentStore:
    """A fresh :class:`SqlAlchemyCommentStore` backed by the test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest fixture.
    :returns: A ready-to-use :class:`SqlAlchemyCommentStore` instance.
    """
    return SqlAlchemyCommentStore(db_uri)


# ── add ───────────────────────────────────────────────────────────────────────


def test_add_returns_comment_with_id(store: SqlAlchemyCommentStore) -> None:
    """``add`` returns a Comment with a non-empty id and correct field values.

    If this test fails the add method is not returning the persisted entity or
    one of the field mappings is broken.
    """
    comment = store.add(
        conversation_id="4e92b5a0c0ee6db3f874f9c4a3f855a5",
        path="src/app.py",
        body="Needs a null check",
        start_index=4,
        end_index=20,
    )

    # The store must assign a non-empty UUID-style id.
    assert comment.id, "add() must return a Comment with a non-empty id"
    assert comment.conversation_id == "4e92b5a0c0ee6db3f874f9c4a3f855a5", (
        "conversation_id must be echoed back exactly as given"
    )
    assert comment.path == "src/app.py"
    assert comment.start_index == 4
    assert comment.end_index == 20
    assert comment.body == "Needs a null check"
    # New comments must start in draft status.
    assert comment.status == "draft", (
        f"Expected new comment status 'draft', got {comment.status!r}"
    )
    # created_at must be a positive epoch timestamp.
    assert comment.created_at > 0, (
        f"created_at must be a positive epoch int, got {comment.created_at!r}"
    )
    # created_by defaults to None when not supplied.
    assert comment.created_by is None, (
        f"created_by should be None when not passed to add(), got {comment.created_by!r}"
    )


def test_add_stores_created_by(store: SqlAlchemyCommentStore) -> None:
    """``add`` with created_by= persists the value and returns it on round-trip.

    Verifies the author email survives the add() call, the _to_entity()
    mapping, and a subsequent get() fetch — the full persistence round-trip.
    If this fails, created_by is either not written to the DB or not mapped
    back onto the entity.
    """
    comment = store.add(
        conversation_id="bc66b3c6d6a8fddc36e804f8117ce753",
        path="src/app.py",
        body="Review this",
        start_index=0,
        end_index=10,
        created_by="alice@example.com",
    )

    # add() return value must carry the author.
    assert comment.created_by == "alice@example.com", (
        f"Expected created_by='alice@example.com' from add(), got {comment.created_by!r}. "
        "The value was not stored or not mapped back onto the entity."
    )

    # get() must also return the stored author.
    fetched = store.get(comment.id, "bc66b3c6d6a8fddc36e804f8117ce753")
    assert fetched is not None
    assert fetched.created_by == "alice@example.com", (
        f"Expected created_by='alice@example.com' from get(), got {fetched.created_by!r}. "
        "The value was persisted but _to_entity() is not mapping the column."
    )


def test_add_is_persisted_and_retrievable(store: SqlAlchemyCommentStore) -> None:
    """Comment added by ``add`` is immediately visible via ``list_for_conversation``.

    Confirms the comment was actually written to the DB, not just returned
    in-memory.
    """
    comment = store.add(
        conversation_id="13e400f5eb2c30843ef6962d4d7755e2",
        path="utils.py",
        body="Add type hint",
        start_index=0,
        end_index=10,
    )

    listed = store.list_for_conversation("13e400f5eb2c30843ef6962d4d7755e2")

    # Exactly one comment should exist for this fresh conversation.
    assert len(listed) == 1, (
        f"Expected 1 comment after one add(), got {len(listed)}. "
        "The comment was not persisted or listing is scoped incorrectly."
    )
    assert listed[0].id == comment.id
    assert listed[0].body == "Add type hint"


# ── list_for_conversation ─────────────────────────────────────────────────────


def test_list_for_conversation_returns_all_comments(store: SqlAlchemyCommentStore) -> None:
    """``list_for_conversation`` without path filter returns all comments."""
    store.add(
        conversation_id="e4607e40f7b85bc408d00d2e11aec4d2",
        path="a.py",
        body="First",
        start_index=0,
        end_index=5,
    )
    store.add(
        conversation_id="e4607e40f7b85bc408d00d2e11aec4d2",
        path="b.py",
        body="Second",
        start_index=0,
        end_index=6,
    )

    all_comments = store.list_for_conversation("e4607e40f7b85bc408d00d2e11aec4d2")

    # Both comments must be returned.
    assert len(all_comments) == 2, (
        f"Expected 2 comments, got {len(all_comments)}. "
        "The path=None case is not returning all conversation comments."
    )
    bodies = {c.body for c in all_comments}
    assert bodies == {"First", "Second"}


def test_comment_pages_use_session_primary_key(store: SqlAlchemyCommentStore) -> None:
    """Pages stay scoped and seek past deleted cursors without sorting or scanning history."""
    conversation_id = "e4607e40f7b85bc408d00d2e11aec4d2"
    comments = sorted(
        [store.add(conversation_id, "a.py", str(index), 0, 1) for index in range(5)],
        key=lambda comment: comment.id,
    )
    other_session = "6a9338d893871f06de26f91e33256762"
    store.add(other_session, "a.py", "other session", 0, 1)
    with workspace_scope(42):
        other_workspace = store.add(conversation_id, "a.py", "other workspace", 0, 1)
        assert store.list_page(conversation_id) == ([other_workspace], None)
    assert store.list_page("0" * 32) == ([], None)
    page, cursor = store.list_page(conversation_id, limit=2)
    assert page == comments[:2]
    assert cursor == comments[1].id
    store.delete(cursor, conversation_id)

    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        page, cursor = store.list_page(conversation_id, limit=2, after_id=cursor)
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)
    assert page == comments[2:4]
    assert cursor == comments[3].id
    assert store.list_page(conversation_id, limit=2, after_id=cursor) == (comments[4:], None)
    assert store.list_page(conversation_id, after_id=comments[-1].id) == ([], None)
    # Summary columns are read on the bounded parent page, without thread scans.
    assert len(queries) == 1
    assert "comment_replies" not in queries[0][0]
    statement, parameters = queries[0]
    with store._engine.connect() as connection:
        assert len(connection.exec_driver_sql(statement, parameters).all()) == 3
        if store._engine.dialect.name == "sqlite":
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
            assert "workspace_id=? AND conversation_id=? AND id>?" in plan
            assert "SCAN" not in plan and "TEMP B-TREE" not in plan


def test_list_for_conversation_with_path_filter(store: SqlAlchemyCommentStore) -> None:
    """``list_for_conversation`` with path= returns only matching comments.

    A comment on a.py must not appear when listing b.py.
    """
    store.add(
        conversation_id="e409b3624c5039913b6f0657675b9acd",
        path="a.py",
        body="On A",
        start_index=0,
        end_index=4,
    )
    store.add(
        conversation_id="e409b3624c5039913b6f0657675b9acd",
        path="b.py",
        body="On B",
        start_index=0,
        end_index=4,
    )

    a_only = store.list_for_conversation("e409b3624c5039913b6f0657675b9acd", path="a.py")
    b_only = store.list_for_conversation("e409b3624c5039913b6f0657675b9acd", path="b.py")

    # Each filtered list must contain exactly the matching comment.
    assert len(a_only) == 1, (
        f"Expected 1 comment for a.py, got {len(a_only)}. "
        "The path filter is not scoping results correctly."
    )
    assert a_only[0].body == "On A"

    assert len(b_only) == 1, f"Expected 1 comment for b.py, got {len(b_only)}"
    assert b_only[0].body == "On B"


def test_list_for_conversation_returns_empty_for_unknown_conversation(
    store: SqlAlchemyCommentStore,
) -> None:
    """``list_for_conversation`` returns [] for a conversation with no comments."""
    result = store.list_for_conversation("690f81b3f95c89d694ed36677e79b8d5")

    # The result must be an empty list, not None or an error.
    assert result == [], f"Expected [] for an unknown conversation, got {result!r}"


def test_list_for_conversation_isolation(store: SqlAlchemyCommentStore) -> None:
    """Comments from conversation A are invisible to conversation B.

    The conversation_id must act as an isolation boundary.
    """
    store.add(
        conversation_id="016472d05105672ff7823ebd24f63f54",
        path="x.py",
        body="Only in A",
        start_index=0,
        end_index=9,
    )

    b_comments = store.list_for_conversation("6a9338d893871f06de26f91e33256762")

    # Conversation B must see zero comments even though conv_A has one.
    assert b_comments == [], (
        f"Expected no comments for conv_B, got {b_comments}. "
        "Comments are leaking across conversation boundaries."
    )


def test_list_for_conversation_ordered_by_created_at(
    store: SqlAlchemyCommentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``list_for_conversation`` returns comments in ``created_at`` ascending order.

    The oldest comment must come first regardless of path or start_index.
    """
    # created_at is seconds-granular; advance the clock a second per add so the
    # two comments get distinct created_at and the chronological assertion does
    # not hinge on the same-second (id) tiebreaker.
    from omnigent.stores.comment_store import sqlalchemy_store as _comment_store_mod

    clock_us = [1_700_000_000_000_000]

    def _fake_now_us() -> int:
        clock_us[0] += 1_000_000
        return clock_us[0]

    monkeypatch.setattr(_comment_store_mod, "now_epoch_us", _fake_now_us)

    c1 = store.add(
        conversation_id="55b5a773fd6bb455278827feb67a0127",
        path="z.py",
        body="First added",
        start_index=0,
        end_index=5,
    )
    c2 = store.add(
        conversation_id="55b5a773fd6bb455278827feb67a0127",
        path="a.py",
        body="Second added",
        start_index=0,
        end_index=6,
    )

    listed = store.list_for_conversation("55b5a773fd6bb455278827feb67a0127")

    # Must be chronological: c1 was added first.
    assert listed[0].id == c1.id, (
        "First comment in listing should be the earliest (c1), "
        f"but got {listed[0].id!r}. The ORDER BY created_at asc may be broken."
    )
    assert listed[1].id == c2.id


# ── get ───────────────────────────────────────────────────────────────────────


def test_get_returns_comment_by_id(store: SqlAlchemyCommentStore) -> None:
    """``get`` returns the matching Comment when the id exists.

    If this test fails, ``get`` is not querying the right row or the
    returned entity has stale/missing field values.
    """
    comment = store.add(
        conversation_id="63cd814e740a2275ab480c351f81868f",
        path="read_me.py",
        body="Checked via get",
        start_index=2,
        end_index=15,
    )

    fetched = store.get(comment.id, "63cd814e740a2275ab480c351f81868f")

    # Must return the same comment, not None.
    assert fetched is not None, (
        "get() returned None for an id that was just added. "
        "The row was not persisted or get() is not querying correctly."
    )
    assert fetched.id == comment.id
    assert fetched.conversation_id == "63cd814e740a2275ab480c351f81868f"
    assert fetched.path == "read_me.py"
    assert fetched.start_index == 2
    assert fetched.end_index == 15
    assert fetched.body == "Checked via get"
    # Status must still be draft — get() must not mutate anything.
    assert fetched.status == "draft", (
        f"Expected status 'draft' (get must not mutate), got {fetched.status!r}"
    )


def test_get_returns_none_for_missing_id(store: SqlAlchemyCommentStore) -> None:
    """``get`` returns ``None`` when the comment id does not exist.

    Verifies the no-row path returns None rather than raising.
    """
    result = store.get("00000000000000000000000000000000", "d6610fc1b7529112f8d20ddb46157fcd")

    assert result is None, (
        f"Expected None for an unknown comment id, got {result!r}. "
        "get() should return None, not raise, for missing ids."
    )


def test_get_returns_none_for_wrong_conversation(store: SqlAlchemyCommentStore) -> None:
    """``get`` returns ``None`` when the comment belongs to another conversation.

    Multi-user isolation: a comment created in conversation A must not be
    readable via ``get`` scoped to conversation B, even when the caller
    knows the exact comment id. If this returns the comment, the scoping is
    broken and any conversation could read another's comments by id.
    """
    comment = store.add(
        conversation_id="a360e9ad819305d9cc7e6bcdbb715734",
        path="owned.py",
        body="Belongs to conv_owner",
        start_index=0,
        end_index=4,
    )

    # Same id, but scoped to a different conversation -> not found.
    cross = store.get(comment.id, "0588a1f3d6aaf7721d0346dc9acda91a")
    assert cross is None, (
        f"Expected None for a comment owned by a different conversation, got {cross!r}. "
        "get() must scope by conversation_id so callers cannot read across conversations."
    )

    # The owning conversation still sees it.
    owned = store.get(comment.id, "a360e9ad819305d9cc7e6bcdbb715734")
    assert owned is not None and owned.id == comment.id, (
        "get() scoped to the owning conversation must still return the comment."
    )


def test_get_does_not_mutate_status(store: SqlAlchemyCommentStore) -> None:
    """``get`` does not change the comment's status or any other field.

    Calling get() twice must return the same status both times, and the
    comment must still be visible with the original status in listings.
    """
    comment = store.add(
        conversation_id="353741d964e52efa38e74f95262504c1",
        path="stable.py",
        body="Should not change",
        start_index=0,
        end_index=6,
    )

    store.get(comment.id, "353741d964e52efa38e74f95262504c1")
    store.get(comment.id, "353741d964e52efa38e74f95262504c1")

    # The listing must show the original draft status unchanged.
    listed = store.list_for_conversation("353741d964e52efa38e74f95262504c1")
    assert len(listed) == 1
    assert listed[0].status == "draft", (
        f"Status changed after get() calls — expected 'draft', got {listed[0].status!r}. "
        "get() must be read-only."
    )


# ── update_comment ────────────────────────────────────────────────────────────


def test_update_comment_status(store: SqlAlchemyCommentStore) -> None:
    """``update_comment`` with status= changes the status field only."""
    comment = store.add(
        conversation_id="59531909b1769df186f9668695aa3600",
        path="api.py",
        body="Original",
        start_index=0,
        end_index=8,
    )

    updated = store.update_comment(
        comment.id, "59531909b1769df186f9668695aa3600", status="addressed"
    )

    assert updated is not None, "update_comment must return the updated Comment"
    # Status must be the new value.
    assert updated.status == "addressed", (
        f"Expected status 'addressed', got {updated.status!r}. "
        "update_comment is not persisting the status change."
    )
    # Body must be unchanged.
    assert updated.body == "Original", (
        f"Body changed unexpectedly: got {updated.body!r}. "
        "update_comment with only status= should not touch body."
    )


def test_update_comment_body(store: SqlAlchemyCommentStore) -> None:
    """``update_comment`` with body= changes the body field only."""
    comment = store.add(
        conversation_id="5a3f8f94d838a8024b482475e2ce5c2f",
        path="api.py",
        body="Old text",
        start_index=0,
        end_index=8,
    )

    updated = store.update_comment(comment.id, "5a3f8f94d838a8024b482475e2ce5c2f", body="New text")

    assert updated is not None
    assert updated.body == "New text", f"Expected body 'New text', got {updated.body!r}"
    # Status must remain 'draft'.
    assert updated.status == "draft", (
        f"Status changed unexpectedly to {updated.status!r}. "
        "update_comment with only body= should not touch status."
    )


def test_update_comment_both_fields(store: SqlAlchemyCommentStore) -> None:
    """``update_comment`` with both status= and body= updates both."""
    comment = store.add(
        conversation_id="708fc3472d67328c52fec6bfc43f6182",
        path="x.py",
        body="Before",
        start_index=0,
        end_index=6,
    )

    updated = store.update_comment(
        comment.id, "708fc3472d67328c52fec6bfc43f6182", status="addressed", body="After"
    )

    assert updated is not None
    assert updated.status == "addressed"
    assert updated.body == "After"


def test_update_comment_returns_none_for_missing(store: SqlAlchemyCommentStore) -> None:
    """``update_comment`` returns ``None`` when the comment id does not exist."""
    result = store.update_comment(
        "00000000000000000000000000000000", "55170ff064f7338e4b05f102f14ddbe4", status="addressed"
    )

    # Must return None, not raise, for an unknown id.
    assert result is None, f"Expected None for an unknown comment id, got {result!r}"


def test_update_comment_wrong_conversation_is_noop(store: SqlAlchemyCommentStore) -> None:
    """``update_comment`` scoped to another conversation does not mutate the comment.

    Multi-user isolation: knowing a comment id from conversation A must not
    let a caller update it via conversation B. The call returns ``None`` and
    the stored status is left unchanged.
    """
    comment = store.add(
        conversation_id="a108c9671b5941a44e5e53fef4204487",
        path="api.py",
        body="Original",
        start_index=0,
        end_index=8,
    )

    result = store.update_comment(
        comment.id, "fb660c10d90982cbb634c240244a7c0c", status="addressed"
    )
    assert result is None, (
        f"Expected None updating a comment owned by another conversation, got {result!r}. "
        "update_comment must scope by conversation_id."
    )

    # The comment must still be draft when read by its real owner.
    owned = store.get(comment.id, "a108c9671b5941a44e5e53fef4204487")
    assert owned is not None and owned.status == "draft", (
        "A cross-conversation update_comment must not have mutated the comment."
    )


# ── delete ────────────────────────────────────────────────────────────────────


def test_delete_returns_comment_and_removes_it(store: SqlAlchemyCommentStore) -> None:
    """``delete`` returns the deleted Comment and removes it from the store."""
    comment = store.add(
        conversation_id="553a265445caf1cdb034abe0b449485d",
        path="delete_me.py",
        body="To be deleted",
        start_index=0,
        end_index=13,
    )

    deleted = store.delete(comment.id, "553a265445caf1cdb034abe0b449485d")

    # The deleted entity must be returned with correct fields.
    assert deleted is not None, "delete() must return the deleted Comment, not None"
    assert deleted.id == comment.id
    assert deleted.body == "To be deleted"

    # The comment must no longer appear in listings.
    remaining = store.list_for_conversation("553a265445caf1cdb034abe0b449485d")
    assert remaining == [], (
        f"Comment still visible after delete: {remaining}. "
        "The DELETE statement did not execute or did not commit."
    )


def test_delete_returns_none_for_missing(store: SqlAlchemyCommentStore) -> None:
    """``delete`` returns ``None`` when the comment id does not exist."""
    result = store.delete("00000000000000000000000000000000", "615ac506e4c8194eb6a15a4035360ccd")

    assert result is None, f"Expected None for an unknown comment id, got {result!r}"


def test_delete_wrong_conversation_is_noop(store: SqlAlchemyCommentStore) -> None:
    """``delete`` scoped to another conversation does not remove the comment.

    Multi-user isolation: a comment created in conversation A must not be
    deletable via conversation B, even with the exact comment id. The call
    returns ``None`` and the comment remains readable by its real owner.
    """
    comment = store.add(
        conversation_id="b79ec71dbcdd4708acad646daa9a022b",
        path="keep.py",
        body="Must survive a cross-conversation delete",
        start_index=0,
        end_index=4,
    )

    result = store.delete(comment.id, "869d69d8f07ffc6bb081041acade5c97")
    assert result is None, (
        f"Expected None deleting a comment owned by another conversation, got {result!r}. "
        "delete must scope by conversation_id."
    )

    # The comment must still exist for its real owner.
    owned = store.get(comment.id, "b79ec71dbcdd4708acad646daa9a022b")
    assert owned is not None and owned.id == comment.id, (
        "A cross-conversation delete must not have removed the comment."
    )


def test_delete_does_not_affect_other_comments(store: SqlAlchemyCommentStore) -> None:
    """Deleting one comment leaves other comments untouched."""
    c1 = store.add(
        conversation_id="a2c6d1428ff14a4ba58383086a770bea",
        path="f.py",
        body="Will survive",
        start_index=0,
        end_index=12,
    )
    c2 = store.add(
        conversation_id="a2c6d1428ff14a4ba58383086a770bea",
        path="f.py",
        body="Will be deleted",
        start_index=50,
        end_index=65,
    )

    store.delete(c2.id, "a2c6d1428ff14a4ba58383086a770bea")

    remaining = store.list_for_conversation("a2c6d1428ff14a4ba58383086a770bea")
    # Only c1 must remain.
    assert len(remaining) == 1, (
        f"Expected 1 remaining comment after deleting c2, got {len(remaining)}"
    )
    assert remaining[0].id == c1.id
    assert remaining[0].body == "Will survive"


# ── remove_conversation ───────────────────────────────────────────────────────


def test_remove_conversation_deletes_all_comments(store: SqlAlchemyCommentStore) -> None:
    """``remove_conversation`` removes every comment for the given conversation."""
    store.add(
        conversation_id="df67bfa0ae95aba2ef18cf456626bac4",
        path="a.py",
        body="First",
        start_index=0,
        end_index=5,
    )
    store.add(
        conversation_id="df67bfa0ae95aba2ef18cf456626bac4",
        path="b.py",
        body="Second",
        start_index=0,
        end_index=6,
    )

    store.remove_conversation("df67bfa0ae95aba2ef18cf456626bac4")

    remaining = store.list_for_conversation("df67bfa0ae95aba2ef18cf456626bac4")
    assert remaining == [], (
        f"Expected [] after remove_conversation, got {remaining}. "
        "remove_conversation did not delete all comments."
    )


def test_remove_conversation_does_not_affect_other_conversations(
    store: SqlAlchemyCommentStore,
) -> None:
    """``remove_conversation`` only removes comments for the specified conversation."""
    store.add(
        conversation_id="aacdf565fffe01a05b5f40d6c4ac83d7",
        path="safe.py",
        body="Survives",
        start_index=0,
        end_index=8,
    )
    store.add(
        conversation_id="af99a53c5b9b2b0c348a388382d563fd",
        path="gone.py",
        body="Removed",
        start_index=0,
        end_index=7,
    )

    store.remove_conversation("af99a53c5b9b2b0c348a388382d563fd")

    kept = store.list_for_conversation("aacdf565fffe01a05b5f40d6c4ac83d7")
    # conv_keep must still have its comment after conv_gone is purged.
    assert len(kept) == 1, (
        f"Expected conv_keep to still have 1 comment, got {len(kept)}. "
        "remove_conversation leaked into another conversation."
    )
    assert kept[0].body == "Survives"


def test_remove_conversation_is_noop_for_unknown_conversation(
    store: SqlAlchemyCommentStore,
) -> None:
    """``remove_conversation`` does not raise when no comments exist for the id."""
    # Should not raise — idempotent delete.
    store.remove_conversation("cbf8681fc01242145feae6727cdb9157")


# ── updated_at & get_comments_fingerprints ──────────────────────────────────────


# One second in microseconds — updated_at is stored in epoch-µs while
# created_at stays epoch-seconds, so expectations scale by this factor.
_US = 1_000_000


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Deterministic write clock for the store under test.

    Patches the ``now_epoch_us`` reference the store module uses for
    all comment timestamps (``created_at`` is derived from the same
    read) so tests can advance time explicitly instead of sleeping.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: Mutable ``{"now": <epoch seconds>}`` dict; assign
        ``clock["now"]`` to move time forward.
    """
    state = {"now": 1_000}
    monkeypatch.setattr(
        "omnigent.stores.comment_store.sqlalchemy_store.now_epoch_us",
        lambda: state["now"] * _US,
    )
    return state


def test_add_sets_updated_at_equal_to_created_at(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """A freshly created comment's ``updated_at`` equals ``created_at``."""
    comment = store.add(
        conversation_id="840c7e6167d54b9d8f4cb718ecfc086c",
        path="src/app.py",
        body="first",
        start_index=0,
        end_index=5,
    )
    # A never-edited comment's updated_at is its creation instant,
    # expressed in microseconds (created_at stays in seconds).
    assert comment.created_at == 1_000
    assert comment.updated_at == 1_000 * _US


def test_update_comment_bumps_updated_at_and_persists(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """A body/status mutation moves ``updated_at`` to the write time."""
    comment = store.add(
        conversation_id="840c7e6167d54b9d8f4cb718ecfc086c",
        path="src/app.py",
        body="first",
        start_index=0,
        end_index=5,
    )
    clock["now"] = 2_000
    updated = store.update_comment(
        comment.id, "840c7e6167d54b9d8f4cb718ecfc086c", status="addressed"
    )

    assert updated is not None
    # updated_at must move to the mutation time while created_at is
    # untouched — if it stayed at the creation instant the session
    # fingerprint would never change on edits and clients would miss
    # the mutation.
    assert updated.updated_at == 2_000 * _US
    assert updated.created_at == 1_000
    # The bump must be persisted, not just present on the returned entity.
    fetched = store.get(comment.id, "840c7e6167d54b9d8f4cb718ecfc086c")
    assert fetched is not None
    assert fetched.updated_at == 2_000 * _US


def test_update_comment_with_no_fields_does_not_bump_updated_at(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """A no-op update (both fields ``None``) leaves ``updated_at`` alone."""
    comment = store.add(
        conversation_id="840c7e6167d54b9d8f4cb718ecfc086c",
        path="src/app.py",
        body="first",
        start_index=0,
        end_index=5,
    )
    clock["now"] = 2_000
    updated = store.update_comment(comment.id, "840c7e6167d54b9d8f4cb718ecfc086c")

    assert updated is not None
    # Nothing changed, so the fingerprint input must not move — a bump
    # here would push spurious "comments changed" frames to clients.
    assert updated.updated_at == 1_000 * _US


def test_get_comments_fingerprints_empty_input_returns_empty(
    store: SqlAlchemyCommentStore,
) -> None:
    """An empty id batch short-circuits to an empty map (no query)."""
    assert store.get_comments_fingerprints([]) == {}


def test_get_comments_fingerprints_omits_conversations_without_comments(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """Conversations with no comments are absent from the result map."""
    store.add(
        conversation_id="69a8f8a1a39c17d4f15f04cac522771e",
        path="src/app.py",
        body="x",
        start_index=0,
        end_index=1,
    )
    result = store.get_comments_fingerprints(
        ["69a8f8a1a39c17d4f15f04cac522771e", "8f438881877c0cdd47df9fff30c8e06e"]
    )
    # Absent (not a zero-count entry) is the contract — the route maps
    # absence to the comments_count=0 / comments_updated_at=None shape.
    assert set(result) == {"69a8f8a1a39c17d4f15f04cac522771e"}


def test_get_comments_fingerprints_batches_counts_and_max_updated_at(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """One batched call returns exact per-conversation count + max."""
    store.add(
        conversation_id="94c349190e241f85a984b3df8f129696",
        path="a.py",
        body="a1",
        start_index=0,
        end_index=1,
    )
    clock["now"] = 1_500
    store.add(
        conversation_id="94c349190e241f85a984b3df8f129696",
        path="a.py",
        body="a2",
        start_index=2,
        end_index=3,
    )
    clock["now"] = 3_000
    store.add(
        conversation_id="bfcc6c068875253adf2f20bf30a19015",
        path="b.py",
        body="b1",
        start_index=0,
        end_index=1,
    )

    result = store.get_comments_fingerprints(
        ["94c349190e241f85a984b3df8f129696", "bfcc6c068875253adf2f20bf30a19015"]
    )

    # Exact values prove the aggregate is grouped per conversation: a
    # cross-conversation max would report 3_000 for conv_a.
    assert result["94c349190e241f85a984b3df8f129696"] == CommentsFingerprint(
        count=2, last_updated_at=1_500 * _US
    )
    assert result["bfcc6c068875253adf2f20bf30a19015"] == CommentsFingerprint(
        count=1, last_updated_at=3_000 * _US
    )


def test_get_comments_fingerprints_reflects_edit(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """An in-place mutation moves ``last_updated_at`` with count unchanged."""
    comment = store.add(
        conversation_id="840c7e6167d54b9d8f4cb718ecfc086c",
        path="a.py",
        body="x",
        start_index=0,
        end_index=1,
    )
    before = store.get_comments_fingerprints(["840c7e6167d54b9d8f4cb718ecfc086c"])[
        "840c7e6167d54b9d8f4cb718ecfc086c"
    ]
    clock["now"] = 2_000
    store.update_comment(comment.id, "840c7e6167d54b9d8f4cb718ecfc086c", status="addressed")
    after = store.get_comments_fingerprints(["840c7e6167d54b9d8f4cb718ecfc086c"])[
        "840c7e6167d54b9d8f4cb718ecfc086c"
    ]

    # The edit is invisible to the count, so the timestamp alone must
    # carry it — this is the reason the updated_at column exists.
    assert before == CommentsFingerprint(count=1, last_updated_at=1_000 * _US)
    assert after == CommentsFingerprint(count=1, last_updated_at=2_000 * _US)


def test_get_comments_fingerprints_reflects_delete_of_older_comment(
    store: SqlAlchemyCommentStore, clock: dict[str, int]
) -> None:
    """Deleting a non-newest comment changes the count, not the max."""
    older = store.add(
        conversation_id="840c7e6167d54b9d8f4cb718ecfc086c",
        path="a.py",
        body="old",
        start_index=0,
        end_index=1,
    )
    clock["now"] = 2_000
    store.add(
        conversation_id="840c7e6167d54b9d8f4cb718ecfc086c",
        path="a.py",
        body="new",
        start_index=2,
        end_index=3,
    )

    store.delete(older.id, "840c7e6167d54b9d8f4cb718ecfc086c")
    after = store.get_comments_fingerprints(["840c7e6167d54b9d8f4cb718ecfc086c"])[
        "840c7e6167d54b9d8f4cb718ecfc086c"
    ]

    # max(updated_at) is blind to this delete (the surviving comment is
    # the newest) — the count drop is what makes the fingerprint move.
    # This is the reason the fingerprint carries a count at all.
    assert after == CommentsFingerprint(count=1, last_updated_at=2_000 * _US)


def test_pr_anchor_persists_through_comment_lifecycle(store: SqlAlchemyCommentStore) -> None:
    """PR context is immutable across edits, status changes and store reloads."""
    from omnigent.entities.comment import PullRequestCommentAnchor

    anchor = PullRequestCommentAnchor(
        "https://github.com/acme/app/pull/1", "LEFT", 9, 7, "a" * 40, "b" * 40
    )
    session_id = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
    comment = store.add(session_id, "old.py", "Fix deleted code", 0, 0, anchor_metadata=anchor)
    loaded = store.get(comment.id, session_id)
    assert loaded is not None
    assert loaded.anchor_metadata == anchor
    store.update_comment(comment.id, session_id, body="Updated", status="addressed")
    restored = store.list_for_conversation(session_id)[0]
    assert restored.anchor_metadata == anchor
    assert restored.body == "Updated"
    assert restored.status == "addressed"
    assert store.get(comment.id, "0" * 32) is None
    deleted = store.delete(comment.id, session_id)
    assert deleted is not None
    assert deleted.anchor_metadata == anchor


def test_delete_conversation_batch_bounds_each_transaction(
    store: SqlAlchemyCommentStore,
) -> None:
    """Each batch deletes at most *limit* of one conversation's comments."""
    conversation = "c7d2e9f0a1b2c3d4e5f6a7b8c9d0e1f2"
    other = "d8e3f0a1b2c3d4e5f6a7b8c9d0e1f2a3"
    for index in range(3):
        store.add(
            conversation_id=conversation,
            path="a.md",
            body=str(index),
            start_index=0,
            end_index=1,
        )
    kept = store.add(conversation_id=other, path="a.md", body="kept", start_index=0, end_index=1)

    deleted = [store.delete_conversation_batch(conversation, limit=2) for _ in range(3)]

    assert deleted == [2, 1, 0]
    assert store.list_for_conversation(conversation) == []
    assert store.list_for_conversation(other) == [kept]
    with pytest.raises(ValueError):
        store.delete_conversation_batch(conversation, limit=0)


def _regressing_clock() -> Callable[[], int]:
    """A clock that moves backwards on every read, like servers with trailing clocks."""
    readings = iter(range(1_000_000, 0, -1_000))
    return lambda: next(readings)


def test_reply_pagination_cap_and_fingerprint(
    store: SqlAlchemyCommentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replies preserve a stable cursor, obey the cap and invalidate comments."""
    from omnigent.db.db_models import SqlCommentReply
    from omnigent.stores.comment_store import MAX_REPLIES_PER_COMMENT, CommentReplyLimitError

    conversation_id = "1" * 32
    parent = store.add(conversation_id, "file.py", "Why?", 0, 1)
    before = store.get_comments_fingerprints([conversation_id])[conversation_id]
    replies = [
        store.add_reply(parent.id, conversation_id, f"Reply {index}")
        for index in range(MAX_REPLIES_PER_COMMENT)
    ]
    assert all(reply is not None for reply in replies)
    summary = store.get(parent.id, conversation_id)
    assert summary is not None and summary.reply_count == 200
    assert summary.last_reply is not None
    assert summary.last_reply.created_at == replies[-1].created_at
    assert summary.last_reply.author_kind == "user"
    # Force timestamp ties to exercise the ID tie-break in the actual storage query.
    with store._session("seed_reply_timestamps") as session:
        session.query(SqlCommentReply).filter_by(
            workspace_id=0, conversation_id=conversation_id
        ).update({"created_at": 7})
    expected = sorted(
        (reply for reply in replies if reply is not None), key=lambda reply: reply.id
    )
    page, cursor = store.list_replies(parent.id, conversation_id, limit=100)
    assert [reply.id for reply in page] == [reply.id for reply in expected[:100]]
    assert cursor == (7, page[-1].id)
    # A late cursor seeks the thread index on (created_at, id) rather than filtering ties.
    statements: list[tuple[str, Any]] = []

    def capture(
        _conn: object, _cursor: object, statement: str, parameters: Any, *_args: object
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "comment_replies" in statement:
            statements.append((statement, parameters))

    for order, comparison in (("asc", ">"), ("desc", "<")):
        statements.clear()
        event.listen(store._engine, "before_cursor_execute", capture)
        try:
            store.list_replies(
                parent.id,
                conversation_id,
                order=order,
                limit=5,
                after_created_at=cursor[0],
                after_id=cursor[1],
            )
        finally:
            event.remove(store._engine, "before_cursor_execute", capture)
        (statement, parameters), *_ = statements
        if store._engine.dialect.name == "sqlite":
            with store._engine.connect() as connection:
                plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
                detail = " ".join(str(row[-1]) for row in plan)
            assert f"(created_at,id){comparison}(?,?)" in detail, detail
    tail, cursor = store.list_replies(
        parent.id, conversation_id, limit=100, after_created_at=cursor[0], after_id=cursor[1]
    )
    assert [reply.id for reply in tail] == [reply.id for reply in expected[100:]]
    assert cursor is None
    descending, cursor = store.list_replies(parent.id, conversation_id, order="desc", limit=100)
    assert [reply.id for reply in descending] == [reply.id for reply in reversed(expected[100:])]
    assert cursor is not None
    tail, cursor = store.list_replies(
        parent.id,
        conversation_id,
        order="desc",
        limit=100,
        after_created_at=cursor[0],
        after_id=cursor[1],
    )
    assert [reply.id for reply in tail] == [reply.id for reply in reversed(expected[:100])]
    assert cursor is None
    assert [reply.id for reply in store.recent_replies(parent.id, conversation_id)] == [
        reply.id for reply in expected[-20:]
    ]
    with pytest.raises(CommentReplyLimitError):
        store.add_reply(parent.id, conversation_id, "One too many")
    after_add = store.get_comments_fingerprints([conversation_id])[conversation_id]
    assert after_add.count == before.count
    assert after_add.last_updated_at > before.last_updated_at
    assert store.delete_reply(parent.id, conversation_id, page[0].id)
    assert not store.delete_reply(parent.id, conversation_id, page[0].id)
    after_delete = store.get_comments_fingerprints([conversation_id])[conversation_id]
    assert after_delete.last_updated_at > after_add.last_updated_at
    assert store.list_for_conversation(conversation_id)[0].reply_count == 199

    # Mutations on different parents must each move the conversation fingerprint, even
    # when the clock stands still or runs behind the stored timestamps.
    for clock in ((lambda: 10), _regressing_clock()):
        monkeypatch.setattr("omnigent.stores.comment_store.sqlalchemy_store.now_epoch_us", clock)
        conversation = uuid.uuid4().hex
        first = store.add(conversation, "a.py", "First", 0, 1)
        second = store.add(conversation, "b.py", "Second", 0, 1)

        def fingerprint(conversation: str = conversation) -> tuple[int, int]:
            value = store.get_comments_fingerprints([conversation])[conversation]
            return value.count, value.last_updated_at

        seen = [fingerprint()]
        replies = []
        for parent in (first, second, first, second):
            replies.append(store.add_reply(parent.id, conversation, "Answer"))
            seen.append(fingerprint())
        for parent, reply in zip((first, second, first, second), replies, strict=True):
            assert reply is not None
            assert store.delete_reply(parent.id, conversation, reply.id)
            seen.append(fingerprint())
        assert len(set(seen)) == len(seen) == 9, seen


@pytest.mark.parametrize(
    ("reply_action", "writer"),
    [("add", "edit"), ("add", "create"), ("delete", "create")],
)
def test_comment_writer_waits_for_a_reply_that_picked_its_timestamp(
    store: SqlAlchemyCommentStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    reply_action: str,
    writer: str,
) -> None:
    """A writer on another thread cannot commit under a reply that already chose a timestamp.

    Otherwise it lands a higher timestamp first and the reply's later commit
    leaves the conversation fingerprint unchanged.
    """
    if store._engine.dialect.name in ("sqlite", "cloudflare_d1"):
        pytest.skip("SQLite serializes every writer, so this needs row locking")
    from omnigent.stores.comment_store import sqlalchemy_store as module
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversation = SqlAlchemyConversationStore(db_uri).create_conversation().id
    replied = store.add(conversation, "a.py", "Question", 0, 1)
    edited = store.add(conversation, "b.py", "Other", 0, 1)
    existing = store.add_reply(replied.id, conversation, "Earlier answer")
    assert existing is not None
    chosen, release = threading.Event(), threading.Event()
    real_timestamp = module._advanced_comment_timestamp
    written: list[Comment] = []

    def pausing_timestamp(*args: Any, **kwargs: Any) -> int:
        value = real_timestamp(*args, **kwargs)
        if threading.current_thread().name == "reply":
            chosen.set()
            assert release.wait(30)
        return value

    errors: list[BaseException] = []
    mutated: list[object] = []

    def mutate_thread() -> None:
        try:
            if reply_action == "add":
                mutated.append(store.add_reply(replied.id, conversation, "Answer"))
            else:
                mutated.append(store.delete_reply(replied.id, conversation, existing.id))
        except BaseException as exc:
            errors.append(exc)

    def concurrent_write() -> None:
        try:
            if writer == "edit":
                comment = store.update_comment(edited.id, conversation, body="Edited")
            else:
                comment = store.add(conversation, "c.py", "New question", 0, 1)
            assert comment is not None
            written.append(comment)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(module, "_advanced_comment_timestamp", pausing_timestamp)
    reply = threading.Thread(target=mutate_thread, name="reply")
    other = threading.Thread(target=concurrent_write)
    reply.start()
    assert chosen.wait(30)
    other.start()
    other.join(1)
    blocked = other.is_alive()
    release.set()
    reply.join(30)
    other.join(30)
    assert not reply.is_alive() and not other.is_alive()
    assert errors == []
    assert blocked, f"the {writer} committed while the reply held its chosen timestamp"
    assert len(mutated) == 1 and mutated[0] not in (None, False)
    after_reply = store.get(replied.id, conversation)
    assert after_reply is not None and len(written) == 1
    # Commit order matches timestamp order, so each commit raised MAX(updated_at).
    assert written[0].updated_at > after_reply.updated_at
    fingerprint = store.get_comments_fingerprints([conversation])[conversation]
    assert fingerprint.last_updated_at == written[0].updated_at


def test_conversation_delete_waits_for_a_comment_writer_holding_its_lock(
    store: SqlAlchemyCommentStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deletion locks the conversation before its comments, so it cannot deadlock a writer.

    Locking comments first would hold the parent row the writer needs next while
    waiting on the conversation row the writer already holds.
    """
    if store._engine.dialect.name in ("sqlite", "cloudflare_d1"):
        pytest.skip("SQLite serializes every writer, so this needs row locking")
    from omnigent.stores.comment_store import sqlalchemy_store as module
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversations = SqlAlchemyConversationStore(db_uri)
    conversation = conversations.create_conversation().id
    parent = store.add(conversation, "a.py", "Question", 0, 1)
    locked, release = threading.Event(), threading.Event()
    real_lock = module._lock_conversation_for_comment_timestamp

    def pausing_lock(session: Any, conversation_id: str) -> None:
        real_lock(session, conversation_id)
        if threading.current_thread().name == "writer":
            locked.set()
            assert release.wait(30)

    monkeypatch.setattr(module, "_lock_conversation_for_comment_timestamp", pausing_lock)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def run(name: str, action: Callable[[], object]) -> None:
        try:
            results[name] = action()
        except BaseException as exc:
            errors.append(exc)

    writer = threading.Thread(
        target=run,
        args=("reply", lambda: store.add_reply(parent.id, conversation, "Answer")),
        name="writer",
    )
    deleter = threading.Thread(
        target=run,
        args=("delete", lambda: asyncio.run(conversations.delete_conversation(conversation))),
    )
    writer.start()
    assert locked.wait(30)
    deleter.start()
    deleter.join(1)
    waited = deleter.is_alive()
    release.set()
    writer.join(30)
    deleter.join(30)
    assert not writer.is_alive() and not deleter.is_alive()
    assert errors == [], errors
    assert waited and results["reply"] is not None and results["delete"] is True
    assert store.get(parent.id, conversation) is None


@pytest.mark.parametrize("body", ["", " \n", "é" * 6001], ids=["empty", "blank", "oversized"])
def test_reply_body_bounds(body: str) -> None:
    from omnigent.stores.comment_store import validate_reply_body

    with pytest.raises(ValueError, match="12,000"):
        validate_reply_body(body)


@pytest.mark.parametrize(
    ("author_kind", "created_by", "message"),
    [
        ("agent", "a@example.test", "Agent replies must not have a user identity"),
        ("user", "a" * 129, "Reply author exceeds"),
    ],
    ids=["agent-with-identity", "overlong-author"],
)
def test_reply_author_attribution_is_validated(
    store: SqlAlchemyCommentStore, author_kind: str, created_by: str, message: str
) -> None:
    parent = store.add("5" * 32, "a.py", "Question", 0, 1)
    with pytest.raises(ValueError, match=message):
        store.add_reply(
            parent.id,
            parent.conversation_id,
            "Answer",
            author_kind=author_kind,
            created_by=created_by,
        )
    assert store.get(parent.id, parent.conversation_id).reply_count == 0


def test_reply_scoping_and_cleanup(
    store: SqlAlchemyCommentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Comment and bounded conversation cleanup leave other tenants intact."""
    conversation_id = "2" * 32
    first = store.add(conversation_id, "a.py", "First", 0, 1)
    second = store.add(conversation_id, "b.py", "Second", 0, 1)
    # A parent delete removes its thread in bounded pages within one transaction.
    paged = store.add(conversation_id, "p.py", "Paged", 0, 1)
    for index in range(5):
        store.add_reply(paged.id, conversation_id, f"Paged {index}")
    monkeypatch.setattr(
        "omnigent.stores.comment_store.sqlalchemy_store.REPLY_CLEANUP_PAGE_SIZE", 2
    )
    deleted_per_statement: list[int] = []

    def record_reply_deletes(conn: object, cursor: Any, statement: str, *args: object) -> None:
        if statement.lstrip().upper().startswith("DELETE FROM COMMENT_REPLIES"):
            deleted_per_statement.append(cursor.rowcount)

    event.listen(store._engine, "after_cursor_execute", record_reply_deletes)
    try:
        assert store.delete(paged.id, conversation_id) is not None
    finally:
        event.remove(store._engine, "after_cursor_execute", record_reply_deletes)
    assert deleted_per_statement == [2, 2, 1]
    assert store.list_replies(paged.id, conversation_id) == ([], None)
    reply = store.add_reply(first.id, conversation_id, "Answer", author_kind="agent")
    assert reply is not None and reply.author_kind == "agent" and reply.created_by is None
    assert store.get_reply(first.id, "3" * 32, reply.id) is None
    assert store.add_reply(first.id, "3" * 32, "Wrong session") is None
    assert not store.delete_reply(second.id, conversation_id, reply.id)
    with workspace_scope(7):
        assert store.get_reply(first.id, conversation_id, reply.id) is None
        tenant_parent = store.add(conversation_id, "c.py", "Tenant", 0, 1)
        tenant_reply = store.add_reply(tenant_parent.id, conversation_id, "Keep")
    store.delete(first.id, conversation_id)
    assert store.list_replies(first.id, conversation_id) == ([], None)
    # More than a cleanup page exercises continuation without a separate fixture.
    for index in range(105):
        store.add_reply(second.id, conversation_id, f"Answer {index}")
    store.remove_conversation(conversation_id)
    assert store.list_replies(second.id, conversation_id) == ([], None)
    with workspace_scope(7):
        assert tenant_reply is not None
        assert store.get_reply(tenant_parent.id, conversation_id, tenant_reply.id) == tenant_reply


def test_reply_body_limits_include_cipher_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.stores.comment_store import validate_reply_body

    class ExpandingCipher:
        def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
            return {"algorithm": "example"}, plaintext + b"x" * 16_383

    validate_reply_body("a" * 12_000)
    from omnigent.db import envelope

    monkeypatch.setitem(envelope._ciphers, envelope.DEFAULT_ENVELOPE_DOMAIN, ExpandingCipher())
    with pytest.raises(ValueError, match=r"12,000.*encrypted storage limit"):
        validate_reply_body("A short message")


def test_reply_summary_tracks_latest_delete_and_edits(store: SqlAlchemyCommentStore) -> None:
    """All comment return paths carry the current metadata without decoding replies."""
    conversation_id = "4" * 32
    parent = store.add(conversation_id, "a.py", "Question", 0, 1)
    first = store.add_reply(parent.id, conversation_id, "First", created_by="a@example.test")
    latest = store.add_reply(parent.id, conversation_id, "Latest", author_kind="agent")
    assert first is not None and latest is not None
    updated = store.update_comment(parent.id, conversation_id, status="addressed")
    assert updated is not None and updated.reply_count == 2
    assert updated.last_reply is not None and updated.last_reply.author_kind == "agent"
    assert store.delete_reply(parent.id, conversation_id, latest.id)
    remaining = store.get(parent.id, conversation_id)
    assert remaining is not None and remaining.reply_count == 1
    assert remaining.last_reply is not None
    assert remaining.last_reply.author_kind == "user"
    assert remaining.last_reply.created_at == first.created_at
    assert store.delete_reply(parent.id, conversation_id, first.id)
    empty = store.list_for_conversation(conversation_id)[0]
    assert empty.reply_count == 0 and empty.last_reply is None


def test_edit_clock_read_after_interleaved_reply(
    store: SqlAlchemyCommentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delayed edit cannot restore the fingerprint from before a reply cycle."""
    import omnigent.stores.comment_store.sqlalchemy_store as module

    conversation_id = "5" * 32
    parent = store.add(conversation_id, "a.py", "Question", 0, 1)
    original = module.run_write_transaction
    clock_reads = []
    monkeypatch.setattr(module, "now_epoch_us", lambda: clock_reads.append(True) or 1)

    def interleave(session_maker, operation, write):
        if operation == "update_comment":
            assert clock_reads == [], "Edit read the clock before acquiring the write transaction"
            reply = store.add_reply(parent.id, conversation_id, "Temporary")
            assert reply is not None
            store.delete_reply(parent.id, conversation_id, reply.id)
        return original(session_maker, operation, write)

    monkeypatch.setattr(module, "run_write_transaction", interleave)
    updated = store.update_comment(parent.id, conversation_id, body="Edited")
    assert updated is not None
    assert updated.updated_at == parent.updated_at + 3
    assert (
        store.get_comments_fingerprints([conversation_id])[conversation_id].last_updated_at
        == updated.updated_at
    )


def test_conversation_cleanup_closes_reply_writers_first(
    store: SqlAlchemyCommentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply attempted as cleanup starts cannot survive the drain."""
    import omnigent.stores.comment_store.sqlalchemy_store as module

    conversation_id = "6" * 32
    parent = store.add(conversation_id, "a.py", "Question", 0, 1)
    store.add_reply(parent.id, conversation_id, "Existing")
    drain = module.delete_conversation_replies

    def interleave(session_maker, conversation):
        assert store.add_reply(parent.id, conversation, "Too late") is None
        drain(session_maker, conversation)

    monkeypatch.setattr(module, "delete_conversation_replies", interleave)
    store.remove_conversation(conversation_id)
    assert store.list_replies(parent.id, conversation_id) == ([], None)


def test_reply_cleanup_stops_when_delete_makes_no_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent drain can remove selected rows before this batch deletes them."""
    from unittest.mock import Mock

    import omnigent.stores.comment_store.sqlalchemy_store as module

    session = Mock()
    selected = Mock()
    selected.all.return_value = [("1" * 32, "2" * 32)] * module.MAX_COMMENT_PAGE_SIZE
    session.execute.side_effect = [selected, Mock(rowcount=0)]
    transactions = []

    def run_batch(session_maker, operation, write):
        transactions.append(operation)
        return write(session)

    monkeypatch.setattr(module, "run_write_transaction", run_batch)
    module.delete_conversation_replies(Mock(), "3" * 32)
    assert transactions == ["remove_reply_batch"]
