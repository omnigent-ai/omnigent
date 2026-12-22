"""Tests for SqlAlchemyFileStore."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import generate_file_id, run_write_transaction
from omnigent.entities import StoredFile
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore, merge_file_metadata

# Files are always listed per session, so pagination/ordering tests
# scope their fixtures to a single session id.
_SID = "94c349190e241f85a984b3df8f129696"


@pytest.fixture()
def file_store(db_uri: str) -> SqlAlchemyFileStore:
    return SqlAlchemyFileStore(db_uri)


def test_create_and_get(file_store: SqlAlchemyFileStore) -> None:
    f = file_store.create(filename="data.csv", bytes=1024)
    assert len(f.id) == 32
    assert f.filename == "data.csv"
    assert f.bytes == 1024

    fetched = file_store.get(f.id)
    assert fetched is not None
    assert fetched.filename == "data.csv"


def test_get_nonexistent(file_store: SqlAlchemyFileStore) -> None:
    assert file_store.get("0017bdafc0b60ad65aff5ea44c8e294d") is None


def test_create_with_content_type(file_store: SqlAlchemyFileStore) -> None:
    f = file_store.create(
        filename="img.png",
        bytes=2048,
        content_type="image/png",
    )
    assert f.content_type == "image/png"


def test_create_with_caller_chosen_id(file_store: SqlAlchemyFileStore) -> None:
    """A caller-chosen file_id is stored verbatim (fork copy pre-allocation)."""
    chosen = "5b2f8f0f36cd08e10b2f3a89ab6a41d7"
    f = file_store.create(
        filename="copy.png",
        bytes=2048,
        content_type="image/png",
        session_id=_SID,
        file_id=chosen,
    )
    assert f.id == chosen

    fetched = file_store.get(chosen, session_id=_SID)
    assert fetched is not None
    assert fetched.filename == "copy.png"


def test_a_free_preferred_id_is_taken_and_each_file_keeps_its_blob_key(
    file_store: SqlAlchemyFileStore,
) -> None:
    preferred = "5b2f8f0f36cd08e10b2f3a89ab6a41d7"
    blob_keys = [generate_file_id() for _ in range(3)]

    def create(blob_key: str) -> StoredFile:
        return file_store.create_with_preferred_id(
            filename="image.png",
            bytes=32,
            content_type="image/png",
            session_id=_SID,
            file_id=preferred,
            blob_key=blob_key,
        )

    first, second = create(blob_keys[0]), create(blob_keys[1])
    assert file_store.delete(first.id, session_id=_SID)
    third = create(blob_keys[2])

    assert [first.id, third.id] == [preferred, preferred]
    assert second.id != preferred
    assert [first.blob_key, second.blob_key, third.blob_key] == blob_keys


def test_a_delete_expecting_earlier_bytes_keeps_a_re_created_row(
    file_store: SqlAlchemyFileStore,
) -> None:
    preferred = "5b2f8f0f36cd08e10b2f3a89ab6a41d7"
    earlier, current = generate_file_id(), generate_file_id()

    def create(blob_key: str) -> StoredFile:
        return file_store.create_with_preferred_id(
            filename="image.png",
            bytes=32,
            content_type="image/png",
            session_id=_SID,
            file_id=preferred,
            blob_key=blob_key,
        )

    create(earlier)
    assert file_store.delete(preferred, session_id=_SID)
    create(current)

    assert not file_store.delete(preferred, session_id=_SID, expected_blob_key=earlier)
    kept = file_store.get(preferred, session_id=_SID)
    assert kept is not None and kept.blob_key == current
    assert file_store.delete(preferred, session_id=_SID, expected_blob_key=current)
    assert file_store.get(preferred, session_id=_SID) is None


def test_source_metadata_round_trips(file_store: SqlAlchemyFileStore) -> None:
    """source_metadata is persisted as JSON and read back as a dict."""
    f = file_store.create(
        filename="shot.webp",
        bytes=2048,
        content_type="image/webp",
        source_metadata={"width": 6000, "height": 4000},
    )
    assert f.source_metadata == {"width": 6000, "height": 4000}

    fetched = file_store.get(f.id)
    assert fetched is not None
    assert fetched.source_metadata == {"width": 6000, "height": 4000}


def test_source_metadata_defaults_none(file_store: SqlAlchemyFileStore) -> None:
    """A file created without source_metadata reads back None (not {})."""
    f = file_store.create(filename="plain.txt", bytes=10)
    assert f.source_metadata is None
    fetched = file_store.get(f.id)
    assert fetched is not None
    assert fetched.source_metadata is None


def test_delete(file_store: SqlAlchemyFileStore) -> None:
    f = file_store.create(filename="temp.txt", bytes=10)
    assert file_store.delete(f.id) is True
    assert file_store.get(f.id) is None
    assert file_store.delete(f.id) is False


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_list_pagination(
    file_store: SqlAlchemyFileStore, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    monkeypatch.setattr("omnigent.stores.file_store.sqlalchemy_store.now_epoch", lambda: 1_000)
    metadata = {"width": 6000, "details": "x" * 8192}
    files = [
        file_store.create(filename=f"f{i}.txt", bytes=i, session_id=_SID, source_metadata=metadata)
        for i in range(4)
    ]

    page1 = file_store.list(session_id=_SID, limit=2, order=order)
    assert len(page1.data) == 2
    assert page1.has_more is True

    statements: list[tuple[str, Any]] = []
    cursor_columns: list[tuple[str, ...]] = []

    def capture(_conn: Any, cursor: Any, statement: str, params: Any, *_args: Any) -> None:
        if statement.startswith("SELECT files."):
            if "LIMIT" in statement:
                statements.append((statement, params))
            else:
                cursor_columns.append(tuple(column[0] for column in cursor.description))

    event.listen(file_store._engine, "after_cursor_execute", capture)
    try:
        page2 = file_store.list(session_id=_SID, limit=2, after=page1.last_id, order=order)
        previous = file_store.list(session_id=_SID, limit=2, before=page2.first_id, order=order)
        same_cursor = file_store.list(
            session_id=_SID, after=page1.last_id, before=page1.last_id, order=order
        )
    finally:
        event.remove(file_store._engine, "after_cursor_execute", capture)
    assert len(page2.data) == 2
    assert page2.has_more is False
    assert previous.data == page1.data
    assert previous.has_more is False
    assert page1.data + page2.data == sorted(
        files, key=lambda item: item.id, reverse=order == "desc"
    )
    assert same_cursor.data == [] and same_cursor.has_more is False
    # The repeated cursor reuses its identity-map entry, without a second lookup.
    assert [
        tuple(column.removeprefix("files_") for column in columns) for columns in cursor_columns
    ] == [("workspace_id", "id", "created_at")] * 3
    assert len(statements) == 3
    for boundary in ("before", "after"):
        assert file_store.list(session_id=_SID, **{boundary: "0" * 32}).data == []
    if file_store._engine.dialect.name == "sqlite":
        with file_store._engine.connect() as connection:
            for statement, params in statements:
                plan = str(
                    connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params).all()
                )
                assert "ix_files_session_id_created_at" in plan and "(created_at,id)" in plan, plan


@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("include_unscoped", [False, True])
def test_list_cursors_remain_workspace_scoped(
    file_store: SqlAlchemyFileStore,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    include_unscoped: bool,
) -> None:
    monkeypatch.setattr("omnigent.stores.file_store.sqlalchemy_store.now_epoch", lambda: 1_000)
    other_session = "bfcc6c068875253adf2f20bf30a19015"
    files = [
        file_store.create(f"f{i}.txt", i, session_id=session_id, file_id=f"{i:031x}a")
        for i, session_id in enumerate(
            (_SID, None, other_session, _SID, None, other_session, _SID), start=1
        )
    ]
    with workspace_scope(42):
        foreign = file_store.create("foreign.txt", 10, session_id=_SID)
        file_store.create("collision.txt", 10, session_id=_SID, file_id=files[2].id)
    visible = sorted(
        [
            item
            for item in files
            if item.session_id == _SID or (include_unscoped and item.session_id is None)
        ],
        key=lambda item: item.id,
        reverse=order == "desc",
    )
    for cursor in files:
        for boundary in ("after", "before"):
            page = file_store.list(
                session_id=_SID,
                order=order,
                include_unscoped=include_unscoped,
                **{boundary: str(uuid.UUID(cursor.id)).upper()},
            )
            expect_lower = (boundary == "after") == (order == "desc")
            assert page.data == [
                item
                for item in visible
                if item.id != cursor.id and (item.id < cursor.id) == expect_lower
            ]
            assert page.has_more is False
    for boundary in ("after", "before"):
        assert file_store.list(session_id=_SID, **{boundary: foreign.id}).data == []


def test_list_order_asc(file_store: SqlAlchemyFileStore) -> None:
    for i in range(3):
        file_store.create(filename=f"f{i}.txt", bytes=i, session_id=_SID)
    page_desc = file_store.list(session_id=_SID, order="desc")
    page_asc = file_store.list(session_id=_SID, order="asc")
    assert [f.id for f in page_asc.data] == list(reversed([f.id for f in page_desc.data]))


def test_list_asc_with_after_cursor(file_store: SqlAlchemyFileStore) -> None:
    for i in range(5):
        file_store.create(filename=f"f{i}.txt", bytes=i, session_id=_SID)

    page1 = file_store.list(session_id=_SID, limit=2, order="asc")
    page2 = file_store.list(session_id=_SID, limit=2, order="asc", after=page1.last_id)
    page3 = file_store.list(session_id=_SID, limit=2, order="asc", after=page2.last_id)

    all_ids = [f.id for f in page1.data + page2.data + page3.data]
    full_asc = file_store.list(session_id=_SID, limit=100, order="asc")
    assert all_ids == [f.id for f in full_asc.data]


# ── Phase 1c: session-scoped file store methods ─────────────────


def test_create_for_session(file_store: SqlAlchemyFileStore) -> None:
    """Session-scoped create records session_id on the file."""
    f = file_store.create(
        session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5",
        filename="report.pdf",
        bytes=5000,
        content_type="application/pdf",
    )
    assert len(f.id) == 32
    assert f.session_id == "4e92b5a0c0ee6db3f874f9c4a3f855a5"
    assert f.filename == "report.pdf"
    assert f.bytes == 5000


def test_get_for_session_validates_ownership(
    file_store: SqlAlchemyFileStore,
) -> None:
    """get_for_session returns None if file belongs to another session."""
    f = file_store.create(
        session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5",
        filename="owned.txt",
        bytes=10,
    )
    assert file_store.get(f.id, session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5") is not None
    assert file_store.get(f.id, session_id="aef8aa8b6e9cf6eda406cb88cf33708c") is None


def test_list_for_session_scopes_to_session(
    file_store: SqlAlchemyFileStore,
) -> None:
    """list_for_session only returns files owned by that session."""
    file_store.create("a1.txt", 1, session_id="94c349190e241f85a984b3df8f129696")
    file_store.create("a2.txt", 2, session_id="94c349190e241f85a984b3df8f129696")
    file_store.create("b1.txt", 3, session_id="bfcc6c068875253adf2f20bf30a19015")
    file_store.create("global.txt", 4)

    page_a = file_store.list(session_id="94c349190e241f85a984b3df8f129696")
    assert len(page_a.data) == 2
    assert all(f.session_id == "94c349190e241f85a984b3df8f129696" for f in page_a.data)

    page_b = file_store.list(session_id="bfcc6c068875253adf2f20bf30a19015")
    assert len(page_b.data) == 1
    assert page_b.data[0].filename == "b1.txt"


def test_delete_for_session_validates_ownership(
    file_store: SqlAlchemyFileStore,
) -> None:
    """delete_for_session refuses to delete a file from another session."""
    f = file_store.create("mine.txt", 10, session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5")
    assert file_store.delete(f.id, session_id="aef8aa8b6e9cf6eda406cb88cf33708c") is False
    assert file_store.get(f.id) is not None
    assert file_store.delete(f.id, session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5") is True
    assert file_store.get(f.id) is None


def test_delete_all_for_session(
    file_store: SqlAlchemyFileStore,
) -> None:
    """delete_all_for_session removes all session files and returns ids."""
    f1 = file_store.create("a.txt", 1, session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5")
    f2 = file_store.create("b.txt", 2, session_id="4e92b5a0c0ee6db3f874f9c4a3f855a5")
    file_store.create("c.txt", 3, session_id="aef8aa8b6e9cf6eda406cb88cf33708c")
    global_f = file_store.create("global.txt", 4)

    deleted_ids = file_store.delete_all_for_session("4e92b5a0c0ee6db3f874f9c4a3f855a5")
    assert set(deleted_ids) == {f1.id, f2.id}
    assert file_store.get(f1.id) is None
    assert file_store.get(f2.id) is None
    other_page = file_store.list(session_id="aef8aa8b6e9cf6eda406cb88cf33708c")
    assert (
        file_store.get(other_page.data[0].id, session_id="aef8aa8b6e9cf6eda406cb88cf33708c")
        is not None
    )
    assert file_store.get(global_f.id) is not None


# ── include_unscoped ──────────────────────────────────────────────


def test_list_include_unscoped_returns_session_and_global_files(
    file_store: SqlAlchemyFileStore,
) -> None:
    """list with include_unscoped=True includes global (session_id=NULL) files."""
    file_store.create("session.txt", 10, session_id="8af356d908005a65f872c246158c6293")
    file_store.create("global.txt", 20)
    file_store.create("other.txt", 30, session_id="1dacb16c401901ed250049177f59e84e")

    page = file_store.list(session_id="8af356d908005a65f872c246158c6293", include_unscoped=True)
    filenames = {f.filename for f in page.data}
    assert "session.txt" in filenames
    assert "global.txt" in filenames
    assert "other.txt" not in filenames


def test_list_include_unscoped_false_excludes_global_files(
    file_store: SqlAlchemyFileStore,
) -> None:
    """list with include_unscoped=False (default) excludes global files."""
    file_store.create("session.txt", 10, session_id="8af356d908005a65f872c246158c6293")
    file_store.create("global.txt", 20)

    page = file_store.list(session_id="8af356d908005a65f872c246158c6293", include_unscoped=False)
    filenames = {f.filename for f in page.data}
    assert "session.txt" in filenames
    assert "global.txt" not in filenames


def _capture_selects(file_store: SqlAlchemyFileStore) -> tuple[list[tuple[str, Any]], Any]:
    """Start recording the store's SELECT statements with their parameters."""
    selects: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append((statement, parameters))

    event.listen(file_store._engine, "before_cursor_execute", capture)
    return selects, capture


def _sqlite_plan(file_store: SqlAlchemyFileStore, statement: str, parameters: Any) -> str:
    with file_store._engine.connect() as connection:
        return str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all())


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_list_include_unscoped_pages_follow_one_merged_order(
    file_store: SqlAlchemyFileStore, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Session and global files page in one (created_at, id) order, each leg index-ordered."""
    other_session = "1dacb16c401901ed250049177f59e84e"
    # Shared timestamps across the legs force the id tie-break in the merge.
    timestamps = iter([100, 100, 100, 200, 200, 300, 300, 300, 400, 500, 500, 600])
    monkeypatch.setattr(
        "omnigent.stores.file_store.sqlalchemy_store.now_epoch", lambda: next(timestamps)
    )
    owners = [_SID, None, other_session, None, _SID, None, _SID, _SID, None, other_session]
    owners += [None, _SID]
    created = [
        file_store.create(f"f{i}.txt", 1, session_id=owner) for i, owner in enumerate(owners)
    ]
    expected = [
        f.id
        for f in sorted(
            (f for f in created if f.session_id in (_SID, None)),
            key=lambda f: (f.created_at, f.id),
            reverse=order == "desc",
        )
    ]
    assert len(expected) == 10

    walked: list[str] = []
    after: str | None = None
    while True:
        page = file_store.list(_SID, limit=3, after=after, order=order, include_unscoped=True)
        walked.extend(f.id for f in page.data)
        assert page.has_more is (len(walked) < len(expected))
        if not page.has_more:
            break
        after = page.last_id
    assert walked == expected

    before_page = file_store.list(
        _SID, limit=3, before=expected[5], order=order, include_unscoped=True
    )
    assert [f.id for f in before_page.data] == expected[:3]
    assert before_page.has_more is True
    before_all = file_store.list(
        _SID, limit=10, before=expected[5], order=order, include_unscoped=True
    )
    assert [f.id for f in before_all.data] == expected[:5]
    assert before_all.has_more is False

    selects, capture = _capture_selects(file_store)
    try:
        page = file_store.list(
            _SID, limit=3, after=expected[2], order=order, include_unscoped=True
        )
    finally:
        event.remove(file_store._engine, "before_cursor_execute", capture)
    assert [f.id for f in page.data] == expected[3:6]
    listing_selects = [(sql, params) for sql, params in selects if "ORDER BY" in sql]
    assert len(listing_selects) == 2
    for statement, parameters in listing_selects:
        # Each leg returns at most limit + 1 rows.
        with file_store._engine.connect() as connection:
            assert len(connection.exec_driver_sql(statement, parameters).all()) <= 4
        if file_store._engine.dialect.name == "sqlite":
            plan = _sqlite_plan(file_store, statement, parameters)
            # The cursor bounds the index range itself, so a deep page still seeks.
            assert "ix_files_session_id_created_at" in plan
            assert "session_id=? AND (created_at,id)" in plan
            assert "TEMP B-TREE" not in plan


# ── list edge cases ───────────────────────────────────────────────


def test_list_empty(file_store: SqlAlchemyFileStore) -> None:
    """list on an empty store returns empty PagedList."""
    page = file_store.list(session_id=_SID)
    assert page.data == []
    assert page.first_id is None
    assert page.last_id is None
    assert page.has_more is False


def test_delete_nonexistent_returns_false(file_store: SqlAlchemyFileStore) -> None:
    """delete returns False for an ID that was never created."""
    result = file_store.delete("e36b9de8c847c2a002707eaf64724dbf")
    assert result is False


# ── blob_key sharing + reference-counted deletion ─────────────────


def test_create_defaults_blob_key_to_id(file_store: SqlAlchemyFileStore) -> None:
    """A normal upload owns its blob: blob_key defaults to the row id."""
    f = file_store.create(filename="own.png", bytes=8, session_id=_SID)
    assert f.blob_key == f.id
    fetched = file_store.get(f.id, session_id=_SID)
    assert fetched is not None
    assert fetched.blob_key == f.id


def test_create_with_shared_blob_key(file_store: SqlAlchemyFileStore) -> None:
    """A fork copy stores a blob_key pointing at the source's blob."""
    source_blob = "aa11bb22cc33dd44ee55ff6677889900"
    fork = file_store.create(
        filename="shared.png",
        bytes=8,
        session_id="1111111111111111e9ed9298fd5a3e21",
        file_id="2222222222222222e9ed9298fd5a3e22",
        blob_key=source_blob,
    )
    assert fork.blob_key == source_blob
    fetched = file_store.get(fork.id, session_id="1111111111111111e9ed9298fd5a3e21")
    assert fetched is not None
    assert fetched.blob_key == source_blob


def test_is_blob_key_orphaned_tracks_shared_references(
    file_store: SqlAlchemyFileStore,
) -> None:
    """A shared blob is orphaned only once its last referencing row is gone."""
    source = file_store.create(filename="img.png", bytes=8, session_id=_SID)
    # A fork copy in another session references the SAME blob.
    fork = file_store.create(
        filename="img.png",
        bytes=8,
        session_id="9999999999999999e9ed9298fd5a3e29",
        blob_key=source.blob_key,
    )

    assert file_store.is_blob_key_orphaned(source.blob_key or source.id) is False

    # Deleting the source row leaves the fork referencing the blob.
    assert file_store.delete(source.id, session_id=_SID) is True
    assert file_store.is_blob_key_orphaned(source.id) is False

    # Only after the fork row is gone is the blob orphaned.
    assert file_store.delete(fork.id, session_id="9999999999999999e9ed9298fd5a3e29") is True
    assert file_store.is_blob_key_orphaned(source.id) is True


def test_is_blob_key_orphaned_true_for_unreferenced_blob(
    file_store: SqlAlchemyFileStore,
) -> None:
    """A blob no row references is reported orphaned."""
    assert file_store.is_blob_key_orphaned("deadbeefdeadbeefdeadbeefdeadbeef") is True


def test_delete_all_for_session_returns_only_orphaned_blobs(
    file_store: SqlAlchemyFileStore,
) -> None:
    """Deleting a source session does not orphan a blob a fork still shares.

    The returned keys are what the caller deletes from the artifact store, so
    a fork's shared blob must be withheld until the fork session is deleted too.
    """
    src_session = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
    fork_session = "aef8aa8b6e9cf6eda406cb88cf33708c"
    shared = file_store.create("shared.png", 8, session_id=src_session)
    solo = file_store.create("solo.png", 8, session_id=src_session)
    file_store.create(
        "shared.png",
        8,
        session_id=fork_session,
        blob_key=shared.blob_key,
    )

    # Deleting the source returns solo's blob (now unreferenced) but NOT the
    # shared blob the fork still points at.
    orphaned = file_store.delete_all_for_session(src_session)
    assert set(orphaned) == {solo.id}

    # Deleting the fork finally orphans the shared blob.
    orphaned_after = file_store.delete_all_for_session(fork_session)
    assert set(orphaned_after) == {shared.blob_key}


def test_delete_session_files_batch_bounds_each_transaction(
    file_store: SqlAlchemyFileStore,
) -> None:
    """Each batch deletes at most *limit* rows and returns their blob keys, shared or not."""
    src_session = "5f03c6b1d1ff7ec4a985a0d5b4a966b6"
    fork_session = "b0f9bb9c7fa0a7fe5b17dc99d044819d"
    shared, *solo = [file_store.create(f"f{i}.txt", 1, session_id=src_session) for i in range(3)]
    file_store.create("f0.txt", 1, session_id=fork_session, blob_key=shared.blob_key)

    batches = [file_store.delete_session_files_batch(src_session, limit=2) for _ in range(3)]

    assert [deleted for deleted, _ in batches] == [2, 1, 0]
    returned = sorted(key for _, keys in batches for key in keys)
    assert returned == sorted([shared.id, *(f.id for f in solo)])
    assert file_store.list(src_session).data == []
    assert file_store.is_blob_key_orphaned(shared.id) is False
    assert all(file_store.is_blob_key_orphaned(f.id) for f in solo)
    with pytest.raises(ValueError):
        file_store.delete_session_files_batch(src_session, limit=0)


def _merge(file_store: SqlAlchemyFileStore, *args: Any, **kwargs: Any) -> StoredFile | None:
    """Run the transaction-level merge helper in its own write transaction."""
    return run_write_transaction(
        file_store._session_immediate,
        "merge_file_metadata",
        lambda session: merge_file_metadata(session, *args, **kwargs),
    )


def test_merge_file_metadata_changes_one_nested_dict_of_a_session_file(
    file_store: SqlAlchemyFileStore,
) -> None:
    """Merging keeps other keys and the session, drops ``None`` values, and checks size."""
    session_id = "6a14d7c2e3a0f8b5c1d9e7f6a5b4c3d2"
    other_session = "7b25e8d3f4b1a9c6d2e0f8a7b6c5d4e3"
    saved = file_store.create(
        "notes.md",
        5,
        session_id=session_id,
        source_metadata={"factory": {"kind": "upload", "folder": "old"}, "width": 3},
    )

    moved = _merge(
        file_store, saved.id, session_id, "factory", {"folder": "design/research"}, max_bytes=1_000
    )
    assert moved is not None and moved.session_id == session_id
    assert moved.source_metadata == {
        "factory": {"kind": "upload", "folder": "design/research"},
        "width": 3,
    }
    top = _merge(file_store, saved.id, session_id, "factory", {"folder": None}, max_bytes=1_000)
    assert top is not None and top.source_metadata == {"factory": {"kind": "upload"}, "width": 3}
    assert file_store.get(saved.id) == top

    # Another session's file, or a missing one, is left alone.
    assert (
        _merge(file_store, saved.id, other_session, "factory", {"folder": "x"}, max_bytes=1_000)
        is None
    )
    assert (
        _merge(
            file_store,
            "0017bdafc0b60ad65aff5ea44c8e294d",
            session_id,
            "factory",
            {},
            max_bytes=1_000,
        )
        is None
    )
    with pytest.raises(ValueError, match="too large"):
        _merge(file_store, saved.id, session_id, "factory", {"folder": "x" * 100}, max_bytes=50)
    assert file_store.get(saved.id) == top
