"""``SqlAlchemyConversationStore.list_spawn_tree_for_policy_page``: the spawn-tree read
policy-engine builds make, with full rows only for the members they read fields from."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.entities import Conversation
from omnigent.stores.conversation_store import SpawnTreeUsage
from omnigent.stores.conversation_store.sqlalchemy_store import (
    _METADATA_ID_BATCH_SIZE,
    SqlAlchemyConversationStore,
)


def _store(tmp_path: Path, split: bool) -> SqlAlchemyConversationStore:
    """A store on one database, or with conversations split from their metadata."""
    return SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}" if split else None,
    )


_SPLIT = pytest.mark.parametrize("split", [False, True], ids=["one-database", "split-database"])


def _tree(store: SqlAlchemyConversationStore) -> dict[str, Any]:
    root = store.create_conversation(labels={"note": "x" * 100})
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
    grandchild = store.create_conversation(kind="sub_agent", parent_conversation_id=child.id)
    archived = store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
    store.update_conversation(archived.id, archived=True)
    others = [
        store.create_conversation(
            kind="sub_agent", parent_conversation_id=root.id, labels={"n": "y"}
        )
        for _ in range(3)
    ]
    other_tree = store.create_conversation()
    store.create_conversation(kind="sub_agent", parent_conversation_id=other_tree.id)
    for i, conv in enumerate([root, child, grandchild, archived, *others], start=1):
        store.set_session_usage(conv.id, {"total_cost_usd": i * 0.5})
    return {"root": root, "child": child, "grandchild": grandchild, "archived": archived}


def _all_pages(store: SqlAlchemyConversationStore, root_id: str, full: frozenset[str], limit: int):
    rows: list[Conversation | SpawnTreeUsage] = []
    pages = 0
    after = None
    while True:
        page = store.list_spawn_tree_for_policy_page(
            root_id, full_row_ids=full, limit=limit, after=after
        )
        assert page is not None
        pages += 1
        rows.extend(page.data)
        if not page.has_more:
            return rows, pages
        after = page.last_id


@_SPLIT
def test_policy_tree_page_holds_the_tree_listings_members(tmp_path: Path, split: bool) -> None:
    """Every member the full listing returns, archived and sub-agents included."""
    store = _store(tmp_path, split)
    tree = _tree(store)
    root, child = tree["root"], tree["child"]
    listing = store.list_conversations(
        kind=None, root_conversation_id=root.id, include_archived=True, limit=100
    ).data
    full_ids = frozenset({root.id, child.id})

    rows, pages = _all_pages(store, root.id, full_ids, limit=100)

    assert pages == 1
    assert sorted(r.id for r in rows) == sorted(c.id for c in listing)
    by_id = {r.id: r for r in rows}
    listed = {c.id: c for c in listing}
    for member_id, row in by_id.items():
        if member_id in full_ids:
            assert isinstance(row, Conversation)
            assert row == store.get_conversation(member_id)
        else:
            assert isinstance(row, SpawnTreeUsage)
            assert row.parent_conversation_id == listed[member_id].parent_conversation_id
            assert row.session_usage == listed[member_id].session_usage
    assert tree["archived"].id in by_id


@_SPLIT
def test_policy_tree_page_pages_by_id(tmp_path: Path, split: bool) -> None:
    """Small pages cover the tree once each, with the last member as the cursor."""
    store = _store(tmp_path, split)
    tree = _tree(store)
    root = tree["root"]
    whole, _ = _all_pages(store, root.id, frozenset({root.id}), limit=100)

    paged, pages = _all_pages(store, root.id, frozenset({root.id}), limit=2)

    assert pages == 4  # 7 members in pages of 2
    assert [r.id for r in paged] == [r.id for r in whole]


def test_policy_tree_page_maps_public_ids(db_uri: str) -> None:
    """Stores that map ids return public ids for members, parents and cursors."""

    class PublicIdStore(SqlAlchemyConversationStore):
        _POLICY_TREE_WALK = True

        def _conversation_storage_id(self, conversation_id: str) -> str:
            return conversation_id.removeprefix("public-")

        def _public_conversation_id(self, stored: str) -> str:
            return f"public-{stored}"

    identity = SqlAlchemyConversationStore(db_uri)
    tree = _tree(identity)
    root = tree["root"]
    plain, _ = _all_pages(identity, root.id, frozenset(), limit=100)
    store = PublicIdStore(db_uri)

    mapped, _ = _all_pages(store, f"public-{root.id}", frozenset(), limit=3)

    assert [(r.id, r.parent_conversation_id, r.session_usage) for r in mapped] == [
        (
            f"public-{r.id}",
            f"public-{r.parent_conversation_id}" if r.parent_conversation_id else None,
            r.session_usage,
        )
        for r in plain
    ]


def test_policy_tree_page_serves_a_subclass_only_once_it_opts_in(db_uri: str) -> None:
    """A subclass may translate ids or filter rows in its own reads, which the walk
    would skip, so it gets ``None`` (the full listing) and no SQL until its own class
    body opts in. Opting in isn't inherited by its subclasses either."""

    class Inherits(SqlAlchemyConversationStore):
        pass

    class OptsIn(SqlAlchemyConversationStore):
        _POLICY_TREE_WALK = True

    class InheritsTheOptIn(OptsIn):
        pass

    root = _tree(SqlAlchemyConversationStore(db_uri))["root"]
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    answers = {}
    for cls in (Inherits, InheritsTheOptIn, OptsIn):
        store = cls(db_uri)
        event.listen(store._conv_engine, "before_cursor_execute", capture)
        try:
            statements.clear()
            answers[cls.__name__] = (
                store.list_spawn_tree_for_policy_page(
                    root.id, full_row_ids=frozenset(), limit=100
                ),
                len(statements),
            )
        finally:
            event.remove(store._conv_engine, "before_cursor_execute", capture)

    assert answers["Inherits"] == (None, 0)
    assert answers["InheritsTheOptIn"] == (None, 0)
    page, _ = answers["OptsIn"]
    assert page is not None and len(page.data) == 7


@_SPLIT
def test_policy_tree_page_reads_no_labels_for_light_members(tmp_path: Path, split: bool) -> None:
    """Labels grow without bound per conversation; only full-row members load them."""
    store = _store(tmp_path, split)
    tree = _tree(store)
    statements: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        statements.append((statement, params))

    engines = {store._conv_engine, store._engine}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", capture)
    try:
        store.list_spawn_tree_for_policy_page(tree["root"].id, full_row_ids=frozenset(), limit=100)
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", capture)

    assert statements and not any("conversation_labels" in s for s, _ in statements)
    if store._conv_engine.dialect.name == "sqlite":
        # The member walk uses the root index in id order, so the limit bounds it.
        walks = [(s, p) for s, p in statements if "root_conversation_id" in s]
        assert walks
        with store._conv_engine.connect() as conn:
            for statement, params in walks:
                plan = " ".join(
                    str(row[-1])
                    for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)
                )
                assert "ix_conversations_root_conversation_id" in plan, plan
                assert "TEMP B-TREE" not in plan, plan


@_SPLIT
def test_usage_page_holds_the_tree_listings_members_and_usage(tmp_path: Path, split: bool) -> None:
    """The usage roll-up's read: the listing's members, archived included, a page at a time.

    A subclass the walk doesn't serve declines it, so the roll-up keeps listing full rows.
    """
    store = _store(tmp_path, split)
    tree = _tree(store)
    root = tree["root"]
    listing = store.list_conversations(
        kind=None, root_conversation_id=root.id, include_archived=True, limit=100
    ).data
    rows: list[SpawnTreeUsage] = []
    after = None
    while True:
        page = store.list_spawn_tree_usage_page(root.id, limit=3, after=after)
        assert page is not None
        rows.extend(page.data)
        if not page.has_more:
            break
        after = page.last_id

    assert all(isinstance(row, SpawnTreeUsage) for row in rows)
    assert {row.id: (row.parent_conversation_id, row.session_usage) for row in rows} == {
        c.id: (c.parent_conversation_id, c.session_usage) for c in listing
    }
    assert len(rows) == len(listing) == 7
    assert tree["archived"].id in {row.id for row in rows}

    class Inherits(SqlAlchemyConversationStore):
        pass

    inherits = Inherits(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}" if split else None,
    )
    assert inherits.list_spawn_tree_usage_page(root.id, limit=100) is None


def test_usage_page_split_database_binds_at_most_one_batch_of_ids(tmp_path: Path) -> None:
    """A split-database page past one batch reads every member's usage, in bounded ``IN`` lists."""
    store = _store(tmp_path, split=True)
    root = store.create_conversation()
    store.set_session_usage(root.id, {"total_cost_usd": 0.25})
    members = [
        store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
        for _ in range(_METADATA_ID_BATCH_SIZE + 1)
    ]
    for i, conv in enumerate(members, start=1):
        store.set_session_usage(conv.id, {"total_cost_usd": float(i)})

    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        if "omnigent_conversation_metadata" in statement and " IN (" in statement:
            statements.append(statement)

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        page = store.list_spawn_tree_usage_page(root.id, limit=1000)
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)

    assert page is not None and not page.has_more
    # One statement per batch, each binding the workspace plus at most one batch of ids.
    assert len(statements) == 2
    assert all(s.count("?") <= _METADATA_ID_BATCH_SIZE + 1 for s in statements)
    usage = {row.id: row.session_usage for row in page.data}
    assert len(page.data) == len(members) + 1
    assert usage[root.id] == {"total_cost_usd": 0.25}
    assert all(usage[conv.id] == {"total_cost_usd": float(i)} for i, conv in enumerate(members, 1))
