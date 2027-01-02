"""Tests for :class:`SqlAlchemyCommentStore`.

Exercises all public CRUD methods against a real SQLite database
(migrations applied via :func:`get_or_create_engine`), following the
same pattern used by :mod:`tests.stores.test_artifact_store`.

The ``db_uri`` fixture in the root conftest creates a fresh per-test
SQLite file and tears it down automatically.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

import pytest
from sqlalchemy import Engine, MetaData, String, create_engine, event, insert
from sqlalchemy.dialects import mysql

from omnigent.db import utils as db_utils
from omnigent.db.db_models import SqlComment, current_workspace_id, workspace_scope
from omnigent.db.enum_codecs import encode_comment_status
from omnigent.db.query_context import current_query_name
from omnigent.entities.comment import Comment, CommentsFingerprint
from omnigent.server.feature_flags import Feature
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import recorded_statements
from tests.db.test_d1_fts_dialect import d1_engine as d1_engine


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


_CONVERSATION = "a" * 32
_APP_PATH = "src/app.py"
_SQLITE_SESSION_SETUP = {"PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"}


def _comment_row(index: int, path: str = _APP_PATH) -> dict[str, Any]:
    # Repeated, descending seconds put ties across page boundaries in PK order.
    created_at = 1_700_000_000 - index % 7
    return {
        "workspace_id": current_workspace_id(),
        "conversation_id": _CONVERSATION,
        "id": f"{2 * index + 2:032x}",
        "path": path,
        "body": f"comment {index}",
        "start_index": index,
        "end_index": index + 1,
        "status": encode_comment_status("draft" if index % 2 else "addressed"),
        "created_at": created_at,
        "updated_at": created_at * 1_000_000 + index,
    }


def _assert_list_parity(
    store: SqlAlchemyCommentStore, path: str | None, row_count: int
) -> list[Comment]:
    engine = store.transaction_engine
    queries: list[tuple[str, Any, str]] = []

    def capture(_conn, _cursor, statement, parameters, context, _many):
        if statement in _SQLITE_SESSION_SETUP:
            return
        assert current_query_name() == "omnigent.comment_store.list_comments"
        # Exercise hint rendering even when the local test database is SQLite.
        mysql_sql = str(context.compiled.statement.compile(dialect=mysql.dialect()))
        queries.append((statement, parameters, mysql_sql))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with serving_features(set()) as active:
            with recorded_statements(engines=[engine]) as legacy_sql:
                legacy = store.list_for_conversation(_CONVERSATION, path=path)
            (statement,) = [sql for sql in legacy_sql if sql not in _SQLITE_SESSION_SETUP]
            assert statement.lstrip().startswith("SELECT")
            assert "ORDER BY comments.created_at, comments.id" in statement
            assert "LIMIT" not in statement and "FORCE INDEX" not in statement
            [(_, _, legacy_mysql)] = queries
            assert "FORCE INDEX" not in legacy_mysql
            if path is not None:
                assert "comments.path =" in statement.split("WHERE", 1)[1]

            active.add(Feature.BOUNDED_STORE_READS_P1)
            bounded = store.list_for_conversation(_CONVERSATION, path=path)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    pages = queries[1:]
    assert len(pages) == row_count // 500 + 1
    for page, (sql, params, mysql_sql) in enumerate(pages):
        assert "FORCE INDEX (PRIMARY)" in mysql_sql
        assert "ORDER BY comments.id ASC" in sql and "LIMIT" in sql
        assert 500 in (params.values() if isinstance(params, dict) else params)
        assert ("FORCE INDEX (PRIMARY)" in sql) == (engine.dialect.name == "mysql")
        if path is not None:
            assert re.search(r"comments\.path = \S+ AS path_matches", sql), sql
            assert "comments.path" not in sql.split("WHERE", 1)[1]
        else:
            assert "path_matches" not in sql
        if engine.dialect.name == "cloudflare_d1":
            assert len(params) <= 100
        if engine.dialect.name == "sqlite":
            assert "LIMIT ? OFFSET ?" in sql and params[-2:] == (500, 0)
            with engine.connect() as conn:
                plan = str(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
            assert "SEARCH comments USING INDEX" in plan
            assert "workspace_id=? AND conversation_id=?" in plan
            assert ("id>?" in plan) == (page > 0)
            assert "TEMP B-TREE" not in plan

    assert bounded == legacy
    return bounded


@pytest.mark.parametrize("count", [0, 1, 499, 500, 501, 1050])
def test_list_for_conversation_bounded_pages(store: SqlAlchemyCommentStore, count: int) -> None:
    rows = [_comment_row(i) for i in range(count)]
    if rows:
        with store.transaction_engine.begin() as conn:
            conn.execute(insert(SqlComment), rows[::-1])
    expected = sorted((row["created_at"], row["id"]) for row in rows)
    for path in (None, _APP_PATH):
        comments = _assert_list_parity(store, path, count)
        assert [(c.created_at, c.id) for c in comments] == expected


def test_list_for_conversation_sparse_path_and_isolation(store: SqlAlchemyCommentStore) -> None:
    # Page one has no matches. Page two ends on a nonmatch, and page three still has hits.
    matches = {500, 730, 1000, 1049}
    rows = [_comment_row(i, _APP_PATH if i in matches else "other.py") for i in range(1050)]
    ws = current_workspace_id()
    neighbors = [
        dict(_comment_row(i), id=f"{2 * i + 1:032x}", conversation_id="b" * 32)
        for i in (0, 499, 500, 999, 1000, 1049)
    ]
    other_workspace = [
        dict(_comment_row(i), workspace_id=ws + 1, body="other workspace") for i in (0, 500, 1049)
    ]
    with store.transaction_engine.begin() as conn:
        conn.execute(insert(SqlComment), rows + neighbors + other_workspace)

    for path in (None, _APP_PATH):
        comments = _assert_list_parity(store, path, len(rows))
        assert {c.start_index for c in comments} == (matches if path else set(range(1050)))
        assert all(
            c.conversation_id == _CONVERSATION and c.body == f"comment {c.start_index}"
            for c in comments
        )
        with workspace_scope(ws + 1):
            other = _assert_list_parity(store, path, len(other_workspace))
            assert [c.body for c in other] == ["other workspace"] * 3


def test_list_for_conversation_path_collation(store: SqlAlchemyCommentStore) -> None:
    engine = store.transaction_engine
    paths = [_APP_PATH, "Src/APP.py", "src/ápp.py", "src/app.py ", "src/other.py"]
    with engine.begin() as conn:
        conn.execute(insert(SqlComment), [_comment_row(i, path) for i, path in enumerate(paths)])
    for path in paths[:-1]:
        comments = _assert_list_parity(store, path, len(paths))
        returned = {c.path for c in comments}
        assert path in returned and "src/other.py" not in returned


def test_list_for_conversation_database_equivalent_paths() -> None:
    # Force SQL equality to differ from Python even on case-sensitive test databases.
    def path_key(value: str) -> str:
        normalized = unicodedata.normalize("NFD", value.casefold().rstrip(" "))
        return "".join(char for char in normalized if not unicodedata.combining(char))

    def compare(left: str, right: str) -> int:
        a, b = path_key(left), path_key(right)
        return (a > b) - (a < b)

    engine = create_engine("sqlite://")
    try:
        table = SqlComment.metadata.tables["comments"].to_metadata(MetaData())
        table.c.path.type = String(4096, collation="path_compare")
        paths = ["Src/APP.py", "src/ápp.py", "src/app.py "]
        with engine.begin() as conn:
            backing = conn.connection.driver_connection
            assert isinstance(backing, sqlite3.Connection)
            backing.create_collation("path_compare", compare)
            table.create(conn)
            conn.execute(insert(SqlComment), [_comment_row(i, p) for i, p in enumerate(paths)])
        with _store_with_engine(engine) as store:
            comments = _assert_list_parity(store, _APP_PATH, len(paths))
            assert {c.path for c in comments} == set(paths)
    finally:
        engine.dispose()


@contextmanager
def _store_with_engine(engine: Engine) -> Iterator[SqlAlchemyCommentStore]:
    uri = engine.url.render_as_string(hide_password=False)
    previous = db_utils._engine_cache.get(uri)
    db_utils._engine_cache[uri] = engine
    try:
        store = SqlAlchemyCommentStore(uri)
        assert store.transaction_engine is engine
        yield store
    finally:
        if previous is None:
            db_utils._engine_cache.pop(uri)
        else:
            db_utils._engine_cache[uri] = previous


def test_list_for_conversation_releases_shared_checkout(db_uri: str) -> None:
    engine = db_utils.create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    with ExitStack() as cleanup:
        cleanup.callback(engine.dispose)
        store = cleanup.enter_context(_store_with_engine(engine))
        rows = [_comment_row(i) for i in range(1050)]
        with engine.begin() as conn:
            conn.execute(insert(SqlComment), rows)

        timeline: list[str] = []

        def record(name: str):
            return lambda *_args: timeline.append(name)

        def on_statement(_conn, _cursor, statement, *_args):
            if statement not in _SQLITE_SESSION_SETUP:
                timeline.append(statement.split()[0])

        event.listen(engine, "before_cursor_execute", on_statement)
        cleanup.callback(event.remove, engine, "before_cursor_execute", on_statement)
        for name in ("checkout", "checkin", "begin", "commit", "rollback"):
            listener = record("end" if name in ("commit", "rollback") else name)
            event.listen(engine, name, listener)
            cleanup.callback(event.remove, engine, name, listener)

        with serving_features(set()) as active:
            for path in (None, _APP_PATH):
                active.discard(Feature.BOUNDED_STORE_READS_P1)
                legacy = store.list_for_conversation(_CONVERSATION, path=path)
                active.add(Feature.BOUNDED_STORE_READS_P1)
                with db_utils.shared_read_scope():
                    warm = store.get(rows[0]["id"], _CONVERSATION)
                    assert warm is not None
                    timeline.clear()
                    assert store.list_for_conversation(_CONVERSATION, path=path) == legacy
                    assert (
                        timeline
                        == ["end", "checkin"]
                        + ["checkout", "begin", "SELECT", "end", "checkin"] * 3
                    )
                    assert store.get(warm.id, _CONVERSATION) == warm


@pytest.mark.parametrize("path", [None, _APP_PATH])
def test_list_for_conversation_d1_bind_budget(d1_engine: Engine, path: str | None) -> None:
    """The D1 fixture serves the real dialect's /raw requests via respx and sqlite3."""
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    assert isinstance(d1_engine.dialect, CloudflareD1Dialect)
    SqlComment.metadata.tables["comments"].create(d1_engine)
    # Base64 text on D1 sorts differently from decoded hex IDs within a second.
    rows = [_comment_row(i, _APP_PATH if i % 3 else "other.py") for i in range(1050)]
    with d1_engine.begin() as conn:
        conn.execute(insert(SqlComment), rows)
    with _store_with_engine(d1_engine) as store:
        comments = _assert_list_parity(store, path, len(rows))
        assert len(comments) == (1050 if path is None else 700)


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
    assert cursor is not None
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
