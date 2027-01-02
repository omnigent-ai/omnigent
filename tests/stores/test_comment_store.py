"""Tests for :class:`SqlAlchemyCommentStore`.

Exercises all public CRUD methods against a real SQLite database
(migrations applied via :func:`get_or_create_engine`), following the
same pattern used by :mod:`tests.stores.test_artifact_store`.

The ``db_uri`` fixture in the root conftest creates a fresh per-test
SQLite file and tears it down automatically.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import event

from omnigent.db.db_models import workspace_scope
from omnigent.entities.comment import CommentsFingerprint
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
    assert len(queries) == 1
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


def test_bounded_comment_fingerprints_uses_union_all_keyset_pages_and_isolates_transactions(
    store: SqlAlchemyCommentStore,
    db_uri: str,
    tmp_path: Any,
) -> None:
    """Bounded comment fingerprints batch PRIMARY seeks, read atomic single-statement snapshots,
    and enforce an overall per-call row budget."""
    import re
    import uuid
    from contextlib import contextmanager
    from typing import Any as _Any

    from sqlalchemy import delete as sa_delete
    from sqlalchemy import insert as sa_insert
    from sqlalchemy.exc import StatementError

    from omnigent.db import utils as db_utils
    from omnigent.db.db_models import SqlComment, current_workspace_id
    from omnigent.db.enum_codecs import encode_comment_status
    from omnigent.db.utils import (
        create_small_pool_engine,
        get_or_create_engine,
        shared_read_scope,
    )
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    engine = get_or_create_engine(db_uri)
    ws = current_workspace_id()

    # Exercise REAL 20-conversation UNION ALL batch size and 500-row fast-path threshold:
    # 25 conversations total (2 batches: 20 + 5), with counts covering 0, 1, exact 500,
    # and 1,050 (where row #1,049 holds a strictly greater timestamp than all rows <= 500!).
    conv_ids = [f"{idx + 1:032x}" for idx in range(25)]
    counts = dict.fromkeys(conv_ids, 0)
    counts[conv_ids[1]] = 1
    counts[conv_ids[2]] = 500  # exact first-page threshold -> atomic single-statement snapshot
    counts[conv_ids[3]] = 1_050  # > 500 -> atomic single-statement snapshot with later max ts
    for idx in range(4, 24):
        counts[conv_ids[idx]] = (idx % 4) + 1

    rows: list[dict[str, _Any]] = []
    comment_seq = 1
    late_max_ts = 5_000_000
    for cid, cnt in counts.items():
        for pos in range(cnt):
            ts = late_max_ts if (cid == conv_ids[3] and pos == 900) else 1_000_000 + pos
            rows.append(
                {
                    "workspace_id": ws,
                    "conversation_id": cid,
                    "id": f"{comment_seq:032x}",
                    "path": "a.py",
                    "start_index": 0,
                    "end_index": 1,
                    "body": "b",
                    "status": encode_comment_status("draft"),
                    "created_at": 1_000,
                    "updated_at": ts,
                }
            )
            comment_seq += 1
    # Other workspace comments under the same conversation_id must never leak.
    rows.append(
        {
            "workspace_id": ws + 1,
            "conversation_id": conv_ids[0],
            "id": f"{comment_seq:032x}",
            "path": "a.py",
            "start_index": 0,
            "end_index": 1,
            "body": "other-ws",
            "status": encode_comment_status("draft"),
            "created_at": 1_000,
            "updated_at": 9_999_999,
        }
    )
    comment_seq += 1
    with engine.begin() as conn:
        for start in range(0, len(rows), 500):
            conn.execute(sa_insert(SqlComment), rows[start : start + 500])

    def _extract_limits(sql: str, params: _Any) -> list[int]:
        if isinstance(params, dict):
            return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
        values: list[int] = []
        for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
            if match.group(1) is not None:
                values.append(int(match.group(1)))
            elif match.group(2) is not None:
                values.append(int(params[sql[: match.start()].count("?")]))
            else:
                values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
        return values

    @contextmanager
    def _observe_comments() -> _Any:
        stmts: list[tuple[str, _Any]] = []
        txns: list[str] = []

        def _on_exec(
            _conn: _Any, _cur: _Any, stmt: str, params: _Any, _ctx: _Any, _many: bool
        ) -> None:
            if "FROM comments" in stmt:
                stmts.append((stmt, params))

        def _on_begin(_conn: _Any) -> None:
            txns.append("begin")

        def _on_end(_conn: _Any) -> None:
            txns.append("end")

        event.listen(engine, "before_cursor_execute", _on_exec)
        event.listen(engine, "begin", _on_begin)
        event.listen(engine, "rollback", _on_end)
        event.listen(engine, "commit", _on_end)
        try:
            yield stmts, txns
        finally:
            event.remove(engine, "before_cursor_execute", _on_exec)
            event.remove(engine, "begin", _on_begin)
            event.remove(engine, "rollback", _on_end)
            event.remove(engine, "commit", _on_end)

    def _capture(
        fn: _Any,
    ) -> tuple[dict[str, CommentsFingerprint], list[tuple[str, _Any]], list[str]]:
        with _observe_comments() as (stmts, txns):
            res = fn()
        return res, stmts, txns

    # Include duplicates, equivalent UUID spellings, and whitespace-containing malformed strings.
    whitespace_malformed = [" " * 32, " " * 30 + "ab"]
    query_ids = [
        *conv_ids,
        conv_ids[3],
        str(uuid.UUID(conv_ids[3])),
        f"conv_{conv_ids[2]}",
        *whitespace_malformed,
    ]
    with serving_features(set()) as active:
        active.discard(Feature.BOUNDED_STORE_READS)
        off_res, off_stmts, _ = _capture(lambda: store.get_comments_fingerprints(query_ids))
        assert len(off_stmts) == 1 and "GROUP BY" in off_stmts[0][0].upper()
        assert "FORCE INDEX" not in off_stmts[0][0]

        active.add(Feature.BOUNDED_STORE_READS)
        with shared_read_scope():
            # Warm the ambient shared-read transaction first.
            assert store.list_for_conversation(conv_ids[1])
            on_res, on_stmts, on_txns = _capture(
                lambda: store.get_comments_fingerprints(query_ids)
            )
            assert store.list_for_conversation(conv_ids[1])

        assert on_res == off_res
        assert on_res[conv_ids[2]].count == 500
        assert on_res[conv_ids[3]] == CommentsFingerprint(count=1_050, last_updated_at=late_max_ts)
        assert conv_ids[0] not in on_res

        # 2 UNION ALL batches (20 + 7 including malformed passthroughs) + 1 single-statement
        # snapshot for conv_ids[2] + 1 single-statement snapshot for conv_ids[3] = 4 statements.
        assert len(on_stmts) == 4
        assert on_txns == ["end"] + ["begin", "end"] * 4
        union_stmts = [s for s, _ in on_stmts if "UNION ALL" in s]
        assert len(union_stmts) == 2
        for stmt, params in on_stmts:
            assert "GROUP BY" not in stmt.upper()
            assert "comments.conversation_id IN" not in stmt
            limits = _extract_limits(stmt, params)
            assert limits and sum(limits) <= 10_001
            if engine.dialect.name == "mysql":
                assert "FORCE INDEX (PRIMARY)" in stmt
            if engine.dialect.name == "sqlite":
                assert len(params) <= 100

        # Single-conversation large branch (exercises len(branches) == 1 path without UNION ALL).
        single_res, single_stmts, _ = _capture(
            lambda: store.get_comments_fingerprints([conv_ids[3]])
        )
        assert single_res == {
            conv_ids[3]: CommentsFingerprint(count=1_050, last_updated_at=late_max_ts)
        }
        assert len(single_stmts) == 2
        assert all("UNION ALL" not in s for s, _ in single_stmts)

        # Deterministic concurrent-mutation regression: 501 comments -> delete one row below
        # row 500 and insert one row above row 500 in a single committed txn between the batch
        # probe and the full snapshot. Single-statement snapshot always returns 501, never 502.
        conv_race = f"{99_001:032x}"
        race_ids = [f"{800_000 + i:032x}" for i in range(501)]
        replacement_id = f"{900_000:032x}"
        replacement_ts = 7_777_777
        with engine.begin() as conn:
            conn.execute(
                sa_insert(SqlComment),
                [
                    {
                        "workspace_id": ws,
                        "conversation_id": conv_race,
                        "id": cid,
                        "path": "race.py",
                        "start_index": 0,
                        "end_index": 1,
                        "body": "r",
                        "status": encode_comment_status("draft"),
                        "created_at": 1_000,
                        "updated_at": 2_000_000 + i,
                    }
                    for i, cid in enumerate(race_ids)
                ],
            )
        mutation_fired = False

        def _replace_between_reads(_conn: _Any) -> None:
            nonlocal mutation_fired
            if mutation_fired:
                return
            mutation_fired = True
            with engine.begin() as conn:
                conn.execute(
                    sa_delete(SqlComment).where(
                        SqlComment.workspace_id == ws,
                        SqlComment.conversation_id == conv_race,
                        SqlComment.id == race_ids[0],
                    )
                )
                conn.execute(
                    sa_insert(SqlComment),
                    [
                        {
                            "workspace_id": ws,
                            "conversation_id": conv_race,
                            "id": replacement_id,
                            "path": "race.py",
                            "start_index": 0,
                            "end_index": 1,
                            "body": "new",
                            "status": encode_comment_status("draft"),
                            "created_at": 1_000,
                            "updated_at": replacement_ts,
                        }
                    ],
                )

        event.listen(engine, "rollback", _replace_between_reads)
        try:
            race_res = store.get_comments_fingerprints([conv_race])
        finally:
            event.remove(engine, "rollback", _replace_between_reads)
        assert mutation_fired
        assert race_res == {
            conv_race: CommentsFingerprint(count=501, last_updated_at=replacement_ts)
        }

        # Populated short-decoded UUID input (" " * 30 + "ab") matches legacy result key & count.
        short_cid = " " * 30 + "ab"
        short_comment = store.add(short_cid, "short.py", "short-body", 0, 1)
        active.discard(Feature.BOUNDED_STORE_READS)
        off_short = store.get_comments_fingerprints([short_cid])
        active.add(Feature.BOUNDED_STORE_READS)
        on_short = store.get_comments_fingerprints([short_cid, "\t" * 30 + "AB"])
        assert on_short == off_short
        if engine.dialect.name != "mysql":
            # SQLite BLOB and PG BYTEA match short-decoded bytes directly; MySQL BINARY(16)
            # zero-pads on insert so both legacy and bounded return {}.
            assert len(on_short) == 1
            assert next(iter(on_short.values())) == CommentsFingerprint(
                count=1, last_updated_at=short_comment.updated_at
            )

        # Workspace isolation parity.
        with workspace_scope(ws + 1):
            active.add(Feature.BOUNDED_STORE_READS)
            other_ws = store.get_comments_fingerprints([conv_ids[0], conv_ids[1]])
            assert other_ws == {
                conv_ids[0]: CommentsFingerprint(count=1, last_updated_at=9_999_999)
            }

        # Statement-budget regression: a heavy conversation (9,000 comments) sorted FIRST
        # followed by 999 empty conversations must stay batched (51 statements, NOT ~982!).
        heavy_first_id = f"{0x0000_0000_0000_0000_0000_0000_0000_0000:032x}"
        empty_999 = [f"{2_000_000 + i:032x}" for i in range(999)]
        heavy_rows = [
            {
                "workspace_id": ws,
                "conversation_id": heavy_first_id,
                "id": f"{3_000_000 + i:032x}",
                "path": "h.py",
                "start_index": 0,
                "end_index": 1,
                "body": "h",
                "status": encode_comment_status("draft"),
                "created_at": 1_000,
                "updated_at": 3_000_000 + i,
            }
            for i in range(9_000)
        ]
        with engine.begin() as conn:
            for start in range(0, len(heavy_rows), 1_000):
                conn.execute(sa_insert(SqlComment), heavy_rows[start : start + 1_000])
        fanout_res, fanout_stmts, _ = _capture(
            lambda: store.get_comments_fingerprints([heavy_first_id, *empty_999])
        )
        assert fanout_res == {
            heavy_first_id: CommentsFingerprint(count=9_000, last_updated_at=3_008_999)
        }
        assert len(fanout_stmts) == 51  # 50 width-20 probes + 1 atomic reread

        # Multi-conversation budget exhaustion: heavy_first_id (9,000) + conv_ids[3] (1,050)
        # exceeds _FINGERPRINT_MAX_ROWS_PER_CALL (10,000) and raises explicitly without truncating.
        with pytest.raises(OmnigentError) as multi_exc:
            store.get_comments_fingerprints([heavy_first_id, conv_ids[3]])
        assert multi_exc.value.code == ErrorCode.INTERNAL_ERROR

        # Multi-batch exhaustion regression: 20 x 499 (9,980) + 20 x 1 (10,000) + 20 x 1 ->
        # outer LIMIT (remaining + 1 = 1) stops batch 3 at 1 row so cumulative rows fetched
        # across the entire call never exceed 10,001 (not 10,020).
        mb_b1 = [f"{50_000 + i:032x}" for i in range(20)]
        mb_b2 = [f"{50_020 + i:032x}" for i in range(20)]
        mb_b3 = [f"{50_040 + i:032x}" for i in range(20)]
        mb_rows: list[dict[str, _Any]] = []
        mb_seq = 5_000_000
        for cid in mb_b1:
            for j in range(499):
                mb_rows.append(
                    {
                        "workspace_id": ws,
                        "conversation_id": cid,
                        "id": f"{mb_seq:032x}",
                        "path": "mb.py",
                        "start_index": 0,
                        "end_index": 1,
                        "body": "m",
                        "status": encode_comment_status("draft"),
                        "created_at": 1_000,
                        "updated_at": 1_000_000 + j,
                    }
                )
                mb_seq += 1
        for cid in [*mb_b2, *mb_b3]:
            mb_rows.append(
                {
                    "workspace_id": ws,
                    "conversation_id": cid,
                    "id": f"{mb_seq:032x}",
                    "path": "mb.py",
                    "start_index": 0,
                    "end_index": 1,
                    "body": "m",
                    "status": encode_comment_status("draft"),
                    "created_at": 1_000,
                    "updated_at": 1_000_000,
                }
            )
            mb_seq += 1
        with engine.begin() as conn:
            for start in range(0, len(mb_rows), 1_000):
                conn.execute(sa_insert(SqlComment), mb_rows[start : start + 1_000])
        with _observe_comments() as (mb_stmts, _):
            with pytest.raises(OmnigentError) as mb_exc:
                store.get_comments_fingerprints([*mb_b1, *mb_b2, *mb_b3])
        assert mb_exc.value.code == ErrorCode.INTERNAL_ERROR
        assert len(mb_stmts) == 3
        # Batch 1: 20 x 500 (9,980 rows); Batch 2: 20 x 1 (20 rows);
        # Batch 3: 20 x 1 with outer LIMIT 1 (1 row) -> exact cumulative total 10,001 <= 10,001.
        assert _extract_limits(*mb_stmts[2])[-1] == 1
        with engine.connect() as conn:
            total_fetched = sum(len(conn.exec_driver_sql(s, p).all()) for s, p in mb_stmts)
        assert total_fetched == 10_001

        # Genuinely invalid non-UUID string raises StatementError identically flag OFF and ON.
        active.discard(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            store.get_comments_fingerprints(["not-a-uuid"])
        active.add(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            store.get_comments_fingerprints(["not-a-uuid"])

        # Exact single-conversation threshold: extending heavy_first_id (9,000 rows) to 9,500
        # succeeds (500 probe + 9,500 reread = 10,000 <= 10,000); adding 1 more row (9,501)
        # exceeds the cumulative 10,000-row budget and raises INTERNAL_ERROR in 2 statements.
        extra_500 = [
            {
                "workspace_id": ws,
                "conversation_id": heavy_first_id,
                "id": f"{3_009_000 + i:032x}",
                "path": "h.py",
                "start_index": 0,
                "end_index": 1,
                "body": "h",
                "status": encode_comment_status("draft"),
                "created_at": 1_000,
                "updated_at": 3_009_000 + i,
            }
            for i in range(500)
        ]
        with engine.begin() as conn:
            conn.execute(sa_insert(SqlComment), extra_500)
        at_cap = store.get_comments_fingerprints([heavy_first_id])
        assert at_cap == {
            heavy_first_id: CommentsFingerprint(count=9_500, last_updated_at=3_009_499)
        }
        with engine.begin() as conn:
            conn.execute(
                sa_insert(SqlComment),
                [
                    {
                        "workspace_id": ws,
                        "conversation_id": heavy_first_id,
                        "id": f"{3_009_500:032x}",
                        "path": "h.py",
                        "start_index": 0,
                        "end_index": 1,
                        "body": "h",
                        "status": encode_comment_status("draft"),
                        "created_at": 1_000,
                        "updated_at": 3_009_500,
                    }
                ],
            )
        with _observe_comments() as (ov_stmts, _):
            with pytest.raises(OmnigentError) as exc_info:
                store.get_comments_fingerprints([heavy_first_id])
        assert exc_info.value.code == ErrorCode.INTERNAL_ERROR
        assert len(ov_stmts) == 2
        assert sum(_extract_limits(s, p)[0] for s, p in ov_stmts) == 10_001

        # Finite-pool regression: register a real 1-connection pool in the engine cache so
        # SqlAlchemyCommentStore constructs through the real get_or_create_engine path untouched.
        finite_uri = f"sqlite:///{tmp_path / 'finite_comment_fp.db'}"
        finite_engine = create_small_pool_engine(finite_uri, pool_size=1, pool_timeout=1)
        prev_engine = db_utils._engine_cache.get(finite_uri)
        db_utils._engine_cache[finite_uri] = finite_engine
        try:
            finite_store = SqlAlchemyCommentStore(finite_uri)
            with finite_engine.begin() as conn:
                conn.execute(sa_insert(SqlComment), rows[:600])
            with shared_read_scope():
                assert finite_store.list_for_conversation(conv_ids[1])
                f_res = finite_store.get_comments_fingerprints(conv_ids[:4])
                assert f_res[conv_ids[2]].count == 500
                assert finite_store.list_for_conversation(conv_ids[1])
        finally:
            if prev_engine is None:
                db_utils._engine_cache.pop(finite_uri, None)
            else:
                db_utils._engine_cache[finite_uri] = prev_engine
            finite_engine.dispose()


def test_bounded_comment_fingerprints_d1_dialect_compilation_stays_within_bind_limit() -> None:
    """Both upstream D1 and deployed SQLite-backed D1 shim stay <= 100 binds with outer LIMIT."""
    from sqlalchemy.dialects.sqlite.base import SQLiteDialect

    d1_mod = pytest.importorskip("sqlalchemy_cloudflare_d1.dialect")
    from omnigent.stores.comment_store import sqlalchemy_store as comment_mod

    conv_ids = [f"{idx + 1:032x}" for idx in range(comment_mod._FINGERPRINT_UNION_CONVS)]
    # Check both upstream CloudflareD1Dialect and SQLiteDialect (inherited verbatim as the
    # statement compiler by deploy/cloudflare/sitecustomize.py's deployed D1 shim).
    for dialect in (d1_mod.CloudflareD1Dialect(), SQLiteDialect()):
        for outer in (None, 1, 11):
            stmt = comment_mod._build_fingerprint_batch_stmt(
                0,
                conv_ids,
                500 if outer is None else 1,
                is_sqlite_family=True,
                batch_limit=outer,
            )
            compiled = stmt.compile(dialect=dialect)
            assert len(compiled.params) <= 100, (
                type(dialect).__name__,
                outer,
                len(compiled.params),
            )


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


def test_comment_fingerprints_batch_parity_and_sql_budget(
    store: SqlAlchemyCommentStore, db_uri: str, clock: dict[str, int]
) -> None:
    import uuid

    from omnigent.db.db_models import current_workspace_id
    from omnigent.entities.comment import PullRequestCommentAnchor
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    ids = [f"abcdef{i:026x}" for i in range(205)]
    anchor = PullRequestCommentAnchor(
        "https://github.com/acme/app/pull/1", "LEFT", 9, 7, "a" * 40, "b" * 40
    )
    expected = {}
    # Put distinct maxima on both sides of each batch boundary and in the short tails.
    for i in range(0, len(ids), 20):
        clock["now"] = 1_000 + i
        review = store.add(ids[i], "a.py", "review", 0, 1)
        expected[ids[i]] = CommentsFingerprint(count=1, last_updated_at=review.updated_at)
    for i in sorted([*range(19, len(ids), 20), 24, 104, 204]):
        store.add(ids[i], "a.py", "draft", 0, 1)
        pr = store.add(ids[i], "a.py", "PR", 0, 0, anchor_metadata=anchor)
        clock["now"] = 2_000 + i
        store.update_comment(pr.id, ids[i], status="addressed")
        expected[ids[i]] = CommentsFingerprint(count=2, last_updated_at=clock["now"] * _US)

    ws = current_workspace_id()
    other = {}
    with workspace_scope(ws + 1):
        clock["now"] = 9_000
        for cid in (ids[0], ids[1], ids[-1]):
            comment = store.add(cid, "b.py", "other workspace", 0, 1)
            other[cid] = CommentsFingerprint(count=1, last_updated_at=comment.updated_at)

    setup = (
        ["PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"]
        if store.transaction_engine.dialect.name == "sqlite"
        else []
    )
    for size in (0, 1, 20, 25, 105, 205):
        batch = [cid.upper() for cid in reversed(ids[:size])]
        aliases = []
        if size > 1:
            batch[0] = str(uuid.UUID(ids[size - 1]))
            aliases = [batch[0], str(uuid.UUID(ids[0])), ids[0]]
        for workspace, data, query in ((ws, expected, batch), (ws + 1, other, batch + aliases)):
            with workspace_scope(workspace), serving_features(set()) as active:
                with recorded_statements(db_uri) as off_sql:
                    off = store.get_comments_fingerprints(query)
                active.add(Feature.BOUNDED_STORE_READS)
                with recorded_statements(db_uri) as on_sql:
                    on = store.get_comments_fingerprints(query)

            assert on == off == {cid: data[cid] for cid in ids[:size] if cid in data}
            if not size:
                assert off_sql == on_sql == []
                continue
            assert len(off_sql) == len(setup) + 1 and off_sql[:-1] == setup
            aggregate = off_sql[-1].upper()
            assert "COUNT(" in aggregate and "MAX(" in aggregate and "GROUP BY" in aggregate
            assert "FORCE INDEX" not in aggregate
            widths = [sql.count("UNION ALL") + 1 for sql in on_sql if "FROM comments" in sql]
            assert widths == [min(20, size - start) for start in range(0, size, 20)]


def test_comment_fingerprints_invalid_uuid_after_full_batch(store: SqlAlchemyCommentStore) -> None:
    from sqlalchemy.exc import StatementError

    from omnigent.server.feature_flags import Feature
    from omnigent.util.uuid import InvalidUuidError
    from tests._helpers.import_host_harness import serving_features

    ids = [f"{i:032x}" for i in range(20)]
    store.add(ids[0], "a.py", "first batch", 0, 1)
    query = [*ids, "z" * 32]
    with serving_features(set()) as active:
        with pytest.raises(StatementError) as off:
            store.get_comments_fingerprints(query)
        active.add(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError) as on:
            store.get_comments_fingerprints(query)
    assert isinstance(off.value.orig, InvalidUuidError)
    assert isinstance(on.value.orig, InvalidUuidError)
    assert on.value.orig.args == off.value.orig.args


def test_comment_fingerprints_warmed_single_connection_across_batches(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.pool import QueuePool

    from omnigent.db import utils as db_utils
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    engine = db_utils.create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    try:
        with monkeypatch.context() as patch:
            patch.setitem(db_utils._engine_cache, db_uri, engine)
            store = SqlAlchemyCommentStore(db_uri)
            ids = [f"{i:032x}" for i in range(41)]
            for cid in ids[::20]:
                store.add(cid, "a.py", "review", 0, 1)
            assert isinstance(engine.pool, QueuePool)
            with db_utils.shared_read_scope(), serving_features(set()) as active:
                off = store.get_comments_fingerprints(ids)
                assert set(off) == set(ids[::20])
                assert engine.pool.checkedout() == 1
                active.add(Feature.BOUNDED_STORE_READS)
                with recorded_statements(engines=[engine]) as statements:
                    assert store.get_comments_fingerprints(ids) == off
                assert sum("FROM comments" in sql for sql in statements) == 3
                assert engine.pool.checkedout() == 0
                assert store.list_for_conversation(ids[-1])
            assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_comment_fingerprints_d1_raw_batch_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import sqlite3
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy import create_engine
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db import utils as db_utils
    from omnigent.db.db_models import SqlComment
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    uri = "cloudflare_d1://acct:token@db"
    reads = []

    def raw(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sql = payload["sql"]
        params = payload.get("params") or []
        assert len(params) <= 100, (sql, len(params))
        if sql.split()[0].upper() in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        if "FROM comments" in sql:
            reads.append(sql)
        cursor = backing.execute(sql, params)
        columns = [column[0] for column in cursor.description or ()]
        return httpx.Response(200, json=_d1_response(columns, cursor.fetchall()))

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        router.post(f"{_D1_BASE}/raw").mock(side_effect=raw)
        engine = create_engine(uri)
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            monkeypatch.setitem(db_utils._engine_cache, uri, engine)
            SqlComment.__table__.create(engine)
            store = SqlAlchemyCommentStore(uri)
            ids = [f"deadbeef{i:024x}" for i in range(45)]
            expected = {}
            for cid in (ids[0], ids[19], ids[20], ids[39], ids[-1]):
                comment = store.add(cid, "a.py", "review", 0, 1)
                expected[cid] = CommentsFingerprint(count=1, last_updated_at=comment.updated_at)
            with serving_features(set()) as active:
                off = store.get_comments_fingerprints(ids)
                assert len(reads) == 1 and "GROUP BY" in reads[0]
                reads.clear()
                active.add(Feature.BOUNDED_STORE_READS)
                assert store.get_comments_fingerprints(ids) == off == expected
                assert [sql.count("UNION ALL") + 1 for sql in reads] == [20, 20, 5]
        finally:
            engine.dispose()


def test_comment_fingerprints_primary_key_plans(store: SqlAlchemyCommentStore) -> None:
    from sqlalchemy.dialects import mysql

    from omnigent.db.db_models import current_workspace_id
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.comment_store.sqlalchemy_store import _build_fingerprint_batch_stmt
    from tests._helpers.import_host_harness import serving_features

    ids = [f"{i:032x}" for i in range(21)]
    store.add(ids[-1], "a.py", "tail", 0, 1)
    engine = store.transaction_engine
    reads = []

    def capture(
        _conn: Any, _cursor: Any, sql: str, params: Any, context: Any, _many: bool
    ) -> None:
        if "FROM comments" in sql:
            reads.append((sql, params, context.compiled.statement))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with serving_features(set()) as active:
            off = store.get_comments_fingerprints(ids)
            active.add(Feature.BOUNDED_STORE_READS)
            assert store.get_comments_fingerprints(ids) == off
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    legacy, full, tail = reads
    legacy_mysql = str(legacy[2].compile(dialect=mysql.dialect()))
    assert "GROUP BY" in legacy_mysql and "FORCE INDEX" not in legacy_mysql
    for batch, (sql, params, _) in ((ids[:20], full), (ids[20:], tail)):
        # MySQL accepts ORDER BY/LIMIT directly in each parenthesized UNION branch.
        stmt = _build_fingerprint_batch_stmt(
            current_workspace_id(), batch, 500, is_sqlite_family=False
        )
        compiled = str(stmt.compile(dialect=mysql.dialect()))
        assert compiled.count("FROM comments FORCE INDEX (PRIMARY)") == len(batch)
        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                plan = [
                    row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
                ]
            seeks = [step for step in plan if "SEARCH comments" in step]
            assert len(seeks) == len(batch), plan
            assert all("workspace_id=? AND conversation_id=?" in step for step in seeks), plan
            assert not any("SCAN comments" in step or "TEMP B-TREE" in step for step in plan), plan
