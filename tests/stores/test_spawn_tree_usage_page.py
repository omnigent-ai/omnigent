"""``list_spawn_tree_usage_page`` against the full-row tree listing it stands in for.

The usage roll-up sums what these pages return instead of listing every tree
member as a full row, so each scenario checks the pages against
``list_conversations(kind=None, root_conversation_id=..., include_archived=True)``
on the same store. Every test runs in single-DB mode and with the metadata in
a separate database.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import StatementError

from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id, workspace_scope
from omnigent.entities import Conversation
from omnigent.entities.pagination import PagedList
from omnigent.errors import StaleCursorError
from omnigent.stores.conversation_store import SpawnTreeUsage
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.util.uuid import InvalidUuidError
from tests._helpers.statements import recorded_statements

_OTHER_WORKSPACE = 424242
# A decimal id: not a spelling the UUID id columns accept.
_NON_UUID_ID = "1234567890123456789"


def _cid(n: int) -> str:
    """A fixed conversation id, so a scenario knows which page each member lands on."""
    return f"{n:032x}"


# Member ids in id order; the ``seeded`` fixture docstring draws the trees.
ROOT, READ, CURSOR, BRANCH, MID, UNREAD, QUIET, BARE = (_cid(n) for n in range(1, 9))
SIBLING_ROOT, SIBLING_CHILD = _cid(0x0A), _cid(0x0B)
OTHER_WORKSPACE_CHILD = _cid(0x0C)
_PARENTS = {
    READ: ROOT,
    CURSOR: ROOT,
    BRANCH: ROOT,
    MID: BRANCH,
    UNREAD: MID,
    QUIET: ROOT,
    BARE: QUIET,
}


def _usage(cost: float) -> dict[str, Any]:
    """A usage document shaped like a harness's cumulative report."""
    return {
        "input_tokens": int(cost * 1000),
        "output_tokens": int(cost * 100),
        "total_tokens": int(cost * 1100),
        "total_cost_usd": cost,
        "policy_cost_usd": cost * 2,
        "by_model": {"model-a": {"input_tokens": int(cost * 1000), "total_cost_usd": cost}},
    }


# BARE records usage too, but losing its metadata row loses that usage with it.
_COSTS = {ROOT: 1.0, READ: 2.0, CURSOR: 4.0, BRANCH: 8.0, MID: 16.0, UNREAD: 32.0}


@pytest.fixture(params=["conversation_store", "split_db_conversation_store"])
def store(request: pytest.FixtureRequest) -> SqlAlchemyConversationStore:
    """The SQL store with one database, then with the metadata in a second one."""
    return request.getfixturevalue(request.param)


@pytest.fixture()
def seeded(store: SqlAlchemyConversationStore) -> SqlAlchemyConversationStore:
    """
    *store* holding these trees, ids in id order (pages run in id order)::

        01 root (archived)
        ├── 02 read        leaf
        ├── 03 cursor      leaf; the last member of a three-member first page
        ├── 04 branch      archived
        │   └── 05 mid
        │       └── 06 unread  leaf
        └── 07 quiet       no usage recorded
            └── 08 bare    no metadata row at all

    A sibling tree (0a → 0b) shares no root with it, and another workspace
    holds a tree whose root reuses ROOT's id.
    """
    store.create_conversation(conversation_id=ROOT)
    for child, parent in _PARENTS.items():
        store.create_conversation(
            conversation_id=child,
            kind="sub_agent",
            parent_conversation_id=parent,
            title=f"worker:{child[-2:]}",
        )
    for conv_id, cost in {**_COSTS, BARE: 64.0}.items():
        store.set_session_usage(conv_id, _usage(cost))
    store.update_conversation(ROOT, archived=True)
    store.update_conversation(BRANCH, archived=True)
    with store._session_immediate("test_drop_metadata") as session:
        session.execute(
            delete(SqlConversationMetadata).where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == BARE,
            )
        )

    store.create_conversation(conversation_id=SIBLING_ROOT)
    store.create_conversation(
        conversation_id=SIBLING_CHILD,
        kind="sub_agent",
        parent_conversation_id=SIBLING_ROOT,
        title="worker:sibling",
    )
    store.set_session_usage(SIBLING_ROOT, _usage(128.0))
    store.set_session_usage(SIBLING_CHILD, _usage(256.0))

    with workspace_scope(_OTHER_WORKSPACE):
        store.create_conversation(conversation_id=ROOT)
        store.create_conversation(
            conversation_id=OTHER_WORKSPACE_CHILD,
            kind="sub_agent",
            parent_conversation_id=ROOT,
            title="worker:elsewhere",
        )
        store.set_session_usage(ROOT, _usage(512.0))
        store.set_session_usage(OTHER_WORKSPACE_CHILD, _usage(1024.0))
    return store


def _full_listing(
    store: SqlAlchemyConversationStore, root_conversation_id: str
) -> dict[str, tuple[str | None, dict[str, Any]]]:
    """The full-row tree listing the usage roll-up falls back to, as ``id → (parent, usage)``."""
    rows: dict[str, tuple[str | None, dict[str, Any]]] = {}
    after: str | None = None
    while True:
        page = store.list_conversations(
            limit=2,
            after=after,
            kind=None,
            root_conversation_id=root_conversation_id,
            include_archived=True,
        )
        for conv in page.data:
            assert conv.id not in rows
            rows[conv.id] = (conv.parent_conversation_id, conv.session_usage)
        if not page.has_more or page.last_id is None:
            return rows
        after = page.last_id


def _walk(
    store: SqlAlchemyConversationStore,
    root_conversation_id: str,
    *,
    limit: int,
    between_pages: Callable[[PagedList[SpawnTreeUsage]], None] | None = None,
) -> list[PagedList[SpawnTreeUsage]]:
    """Page a tree's usage to the end the way the roll-up does, resuming after each ``last_id``."""
    pages: list[PagedList[SpawnTreeUsage]] = []
    after: str | None = None
    while True:
        page = store.list_spawn_tree_usage_page(root_conversation_id, limit=limit, after=after)
        assert page is not None
        pages.append(page)
        if not page.has_more or page.last_id is None:
            return pages
        if between_pages is not None and len(pages) == 1:
            between_pages(page)
        after = page.last_id


def _as_listing(pages: list[PagedList[SpawnTreeUsage]]) -> dict[str, tuple[str | None, Any]]:
    """Pages as ``id → (parent, usage)``, failing on a member read twice."""
    rows: dict[str, tuple[str | None, Any]] = {}
    for page in pages:
        for row in page.data:
            assert row.id not in rows, f"{row.id} read twice"
            rows[row.id] = (row.parent_conversation_id, row.session_usage)
    return rows


@pytest.mark.parametrize("limit", [1, 2, 3, 100])
def test_pages_read_the_full_listings_members_and_usage(
    seeded: SqlAlchemyConversationStore, limit: int
) -> None:
    """
    Pages cover exactly the full listing's members, parents and usage, in id order.

    Archived members and every depth are in; the sibling tree and the other
    workspace's same-id tree are out; a member with no usage, or no metadata
    row at all, reads ``{}`` as it does in a full row.
    """
    pages = _walk(seeded, ROOT, limit=limit)

    listing = _as_listing(pages)
    assert listing == _full_listing(seeded, ROOT)
    assert set(listing) == {ROOT, *_PARENTS}
    assert listing[ROOT] == (None, _usage(1.0))
    assert listing[UNREAD] == (MID, _usage(32.0))
    assert listing[QUIET] == (ROOT, {})
    assert listing[BARE] == (QUIET, {})
    ids = [row.id for page in pages for row in page.data]
    assert ids == sorted(ids)
    for page in pages:
        assert 0 < len(page.data) <= limit
        assert (page.first_id, page.last_id) == (page.data[0].id, page.data[-1].id)
    assert [page.has_more for page in pages] == [True] * (len(pages) - 1) + [False]

    assert _as_listing(_walk(seeded, SIBLING_ROOT, limit=limit)) == _full_listing(
        seeded, SIBLING_ROOT
    )
    with workspace_scope(_OTHER_WORKSPACE):
        assert _as_listing(_walk(seeded, ROOT, limit=limit)) == {
            ROOT: (None, _usage(512.0)),
            OTHER_WORKSPACE_CHILD: (ROOT, _usage(1024.0)),
        }


def test_a_tree_with_no_members_reads_one_empty_page(store: SqlAlchemyConversationStore) -> None:
    page = store.list_spawn_tree_usage_page(_cid(0xFF), limit=10)

    assert page is not None
    assert page.data == []
    assert (page.first_id, page.last_id, page.has_more) == (None, None, False)


def test_members_deleted_between_pages_are_neither_skipped_nor_repeated(
    seeded: SqlAlchemyConversationStore,
) -> None:
    """
    Deleting members other than the cursor mid-walk leaves the rest read exactly once.

    One already-read member and one not yet reached are deleted after the
    first page; the walk still reads every surviving member once.
    """

    def delete_two(page: PagedList[SpawnTreeUsage]) -> None:
        assert [row.id for row in page.data] == [ROOT, READ, CURSOR]
        for conv_id in (READ, UNREAD):
            assert asyncio.run(seeded.delete_conversation(conv_id))

    listing = _as_listing(_walk(seeded, ROOT, limit=3, between_pages=delete_two))

    after_deletes = _full_listing(seeded, ROOT)
    assert set(after_deletes) == {ROOT, CURSOR, BRANCH, MID, QUIET, BARE}
    assert listing == {**after_deletes, READ: (ROOT, _usage(2.0))}


@pytest.mark.parametrize("move", [False, True], ids=["deleted", "recreated-in-another-tree"])
def test_a_cursor_that_left_the_tree_raises_stale_cursor(
    seeded: SqlAlchemyConversationStore, move: bool
) -> None:
    """
    A cursor member deleted, or recreated under another root, ends the page walk loudly.

    Paging on from a cursor outside the tree would sum two different trees'
    snapshots, so the next page raises and the roll-up restarts.
    """
    first = seeded.list_spawn_tree_usage_page(ROOT, limit=3)
    assert first is not None and first.last_id == CURSOR and first.has_more
    assert asyncio.run(seeded.delete_conversation(CURSOR))
    if move:
        seeded.create_conversation(
            conversation_id=CURSOR,
            kind="sub_agent",
            parent_conversation_id=SIBLING_ROOT,
            title="worker:moved",
        )

    with pytest.raises(StaleCursorError):
        seeded.list_spawn_tree_usage_page(ROOT, limit=3, after=CURSOR)
    if move:
        moved = seeded.list_spawn_tree_usage_page(SIBLING_ROOT, limit=10)
        assert moved is not None and CURSOR in {row.id for row in moved.data}


def test_a_cursor_from_another_workspace_raises_stale_cursor(
    seeded: SqlAlchemyConversationStore,
) -> None:
    """The cursor check reads only the current workspace, like the member read."""
    with workspace_scope(_OTHER_WORKSPACE), pytest.raises(StaleCursorError):
        seeded.list_spawn_tree_usage_page(ROOT, limit=3, after=CURSOR)


def _raises_invalid_uuid(read: Callable[[], object]) -> None:
    """*read* fails binding an id that isn't a UUID, before any row is read."""
    with pytest.raises(StatementError) as raised:
        read()
    assert isinstance(raised.value.orig, InvalidUuidError)


def test_capped_tree_usage_reads_as_before_and_accepts_only_uuid_ids(
    seeded: SqlAlchemyConversationStore,
) -> None:
    """
    ``list_spawn_tree_usage`` keeps its inputs, results and failure unchanged.

    It shares its statements with the page read, but still takes no cursor,
    caps at *limit* in id order, resolves the UUID spellings the id columns
    accept, and raises at the id bind for anything else rather than
    reading rows.
    """
    capped = seeded.list_spawn_tree_usage(ROOT, limit=3)
    assert [row.id for row in capped.data] == [ROOT, READ, CURSOR]
    assert (capped.first_id, capped.last_id, capped.has_more) == (ROOT, CURSOR, True)
    whole = seeded.list_spawn_tree_usage(ROOT, limit=100)
    assert not whole.has_more
    assert {
        row.id: (row.parent_conversation_id, row.session_usage) for row in whole.data
    } == _full_listing(seeded, ROOT)
    assert seeded.list_spawn_tree_usage(f"conv_{ROOT}", limit=100) == whole

    _raises_invalid_uuid(lambda: seeded.list_spawn_tree_usage(_NON_UUID_ID, limit=10))


@pytest.mark.parametrize(
    ("root", "after"),
    [(_NON_UUID_ID, None), (ROOT, _NON_UUID_ID), (_NON_UUID_ID, CURSOR)],
    ids=["root", "cursor", "root-with-cursor"],
)
def test_the_usage_page_accepts_only_uuid_ids(
    seeded: SqlAlchemyConversationStore, root: str, after: str | None
) -> None:
    """A root or cursor that isn't a UUID fails at the id bind, as the capped read's root does."""
    _raises_invalid_uuid(lambda: seeded.list_spawn_tree_usage_page(root, limit=3, after=after))


class _FullRows:
    """*store* with its usage read declined, so the roll-up lists full rows instead."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self._store = store

    def list_spawn_tree_usage_page(self, *_args: object, **_kwargs: object) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


def test_session_usage_through_the_usage_read_matches_full_rows_for_every_member(
    seeded: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``load_session_usage`` sums the same through the usage read as through full rows."""
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    full_rows = _FullRows(seeded)
    for conv_id in (ROOT, *_PARENTS, SIBLING_ROOT, SIBLING_CHILD):
        assert load_session_usage(conv_id, seeded) == load_session_usage(conv_id, full_rows)  # type: ignore[arg-type]
    root_usage = load_session_usage(ROOT, seeded)
    assert root_usage["total_cost_usd"] == sum(_COSTS.values())
    assert root_usage["by_model"]["model-a"]["total_cost_usd"] == sum(_COSTS.values())
    assert load_session_usage(BRANCH, seeded)["total_cost_usd"] == 8.0 + 16.0 + 32.0


@pytest.mark.parametrize("move", [False, True], ids=["deleted", "recreated-in-another-tree"])
def test_session_usage_restarts_when_the_cursor_leaves_the_tree_mid_walk(
    seeded: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch, move: bool
) -> None:
    """
    The roll-up restarts a walk whose cursor left the tree, and sums the tree as it now is.

    The cursor member goes between the first and second page; the restarted
    walk must equal a full-row listing of the tree after the change.
    """
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    read_page = seeded.list_spawn_tree_usage_page
    cursors: list[str | None] = []

    def read_page_then_drop_the_cursor(
        root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> PagedList[SpawnTreeUsage] | None:
        if after == CURSOR and cursors.count(CURSOR) == 0:
            assert asyncio.run(seeded.delete_conversation(CURSOR))
            if move:
                seeded.create_conversation(
                    conversation_id=CURSOR,
                    kind="sub_agent",
                    parent_conversation_id=SIBLING_ROOT,
                    title="worker:moved",
                )
        cursors.append(after)
        return read_page(root_conversation_id, limit=limit, after=after)

    monkeypatch.setattr(seeded, "list_spawn_tree_usage_page", read_page_then_drop_the_cursor)

    usage = load_session_usage(ROOT, seeded, root_conversation_id=ROOT)

    # The first page, the stale second page, then the restarted walk.
    assert cursors[:3] == [None, CURSOR, None]
    assert usage == load_session_usage(ROOT, _FullRows(seeded))  # type: ignore[arg-type]
    assert usage["total_cost_usd"] == sum(_COSTS.values()) - _COSTS[CURSOR]


def test_each_page_reads_ids_parents_and_usage_alone(
    seeded: SqlAlchemyConversationStore,
) -> None:
    """
    A page is one member read and one usage read, plus the cursor check after the first page.

    No labels and no other metadata columns: the roll-up needs neither, and
    decoding them for every member is the work this read exists to skip.
    """
    with recorded_statements(engines=[seeded._conv_engine, seeded._engine]) as statements:
        pages = _walk(seeded, ROOT, limit=3)

    assert len(pages) == 3
    selects = [" ".join(s.split()) for s in statements if s.lstrip().startswith("SELECT")]
    projections = [s.split(" FROM ", 1) for s in selects]
    member_page = "conversations.id, conversations.parent_conversation_id"
    cursor_check = "conversations.id"
    usage_read = "omnigent_conversation_metadata.id, omnigent_conversation_metadata.session_usage"
    # Page 1: members, usage. Pages 2 and 3: cursor check, members, usage.
    assert [columns.removeprefix("SELECT ") for columns, _ in projections] == [
        member_page,
        usage_read,
        *([cursor_check, member_page, usage_read] * 2),
    ], selects
    assert not any("conversation_labels" in source for _, source in projections)


_StoreT = TypeVar("_StoreT", bound=SqlAlchemyConversationStore)


class _ListingStore(SqlAlchemyConversationStore):
    """Overrides ``list_conversations``, as a store that translates ids or filters rows does."""

    def __init__(self, *uris: str) -> None:
        super().__init__(*uris)
        self.tree_listings = 0

    def list_conversations(self, *args: object, **kwargs: object) -> PagedList[Conversation]:
        if kwargs.get("root_conversation_id") is not None:
            self.tree_listings += 1
        return super().list_conversations(*args, **kwargs)  # type: ignore[arg-type]


class _ListingStoreWithItsOwnPages(_ListingStore):
    """Also overrides the usage page read, delegating to the SQL store's."""

    def __init__(self, *uris: str) -> None:
        super().__init__(*uris)
        self.pages = 0

    def list_spawn_tree_usage_page(
        self, root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> PagedList[SpawnTreeUsage] | None:
        self.pages += 1
        return super().list_spawn_tree_usage_page(root_conversation_id, limit=limit, after=after)


def _over_the_same_databases(
    store: SqlAlchemyConversationStore, store_type: Callable[..., _StoreT]
) -> _StoreT:
    return store_type(
        store._engine.url.render_as_string(hide_password=False),
        store._conv_engine.url.render_as_string(hide_password=False),
    )


def test_a_subclass_overriding_list_conversations_keeps_the_full_row_roll_up(
    seeded: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The usage read declines for a subclass that overrides only ``list_conversations``.

    Such a subclass may translate ids or filter rows there, which this read
    would skip, so the roll-up lists full rows through it, with the same sums.
    """
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    subclass = _over_the_same_databases(seeded, _ListingStore)

    assert subclass.list_spawn_tree_usage_page(ROOT, limit=3) is None
    usage = load_session_usage(ROOT, subclass, root_conversation_id=ROOT)
    assert subclass.tree_listings > 0
    assert usage == load_session_usage(ROOT, _FullRows(seeded))  # type: ignore[arg-type]
    assert usage["total_cost_usd"] == sum(_COSTS.values())


def test_a_subclass_overriding_the_usage_read_gets_its_own_pages(
    seeded: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subclass that overrides the usage read itself keeps it, and may build on this one."""
    from omnigent.runtime.policies import builder as builder_mod
    from omnigent.runtime.policies.builder import load_session_usage

    monkeypatch.setattr(builder_mod, "_SUBTREE_USAGE_PAGE_SIZE", 3)
    subclass = _over_the_same_databases(seeded, _ListingStoreWithItsOwnPages)
    assert isinstance(subclass, _ListingStoreWithItsOwnPages)

    assert _as_listing(_walk(subclass, ROOT, limit=3)) == _full_listing(seeded, ROOT)
    subclass.pages = 0
    usage = load_session_usage(ROOT, subclass, root_conversation_id=ROOT)
    # Eight members at three a page, and no full-row listing.
    assert (subclass.pages, subclass.tree_listings) == (3, 0)
    assert usage == load_session_usage(ROOT, _FullRows(seeded))  # type: ignore[arg-type]


class _DecimalIdStore(SqlAlchemyConversationStore):
    """
    An adapter whose public session ids are decimal, translated in two reads only.

    Like a deployment adapter over SQL persistence, it maps ids in
    ``get_conversation`` and ``list_conversations`` and inherits every other
    read unchanged.
    """

    @staticmethod
    def public(stored: str) -> str:
        return str(int(stored, 16))

    @staticmethod
    def stored(public: str) -> str:
        return f"{int(public):032x}"

    def _public_row(self, conv: Conversation | None) -> Conversation | None:
        if conv is None:
            return None
        return replace(
            conv,
            id=self.public(conv.id),
            root_conversation_id=self.public(conv.root_conversation_id),
            parent_conversation_id=(
                self.public(conv.parent_conversation_id) if conv.parent_conversation_id else None
            ),
        )

    def get_conversation(self, conversation_id: str, **kwargs: Any) -> Conversation | None:
        return self._public_row(super().get_conversation(self.stored(conversation_id), **kwargs))

    def list_conversations(self, *args: object, **kwargs: object) -> PagedList[Conversation]:
        root = kwargs.get("root_conversation_id")
        if isinstance(root, str):
            kwargs["root_conversation_id"] = self.stored(root)
        page = super().list_conversations(*args, **kwargs)  # type: ignore[arg-type]
        page.data = [row for row in map(self._public_row, page.data) if row is not None]
        return page


def test_a_decimal_id_adapters_inherited_tree_reads_behave_as_before(
    seeded: SqlAlchemyConversationStore,
) -> None:
    """
    A decimal-id adapter's inherited tree reads keep their behavior.

    The capped ``list_spawn_tree_usage`` still binds the decimal root as given
    and fails at the id bind rather than reading untranslated rows, and the
    usage page read declines, so the roll-up lists rows through the adapter.
    """
    adapter = _over_the_same_databases(seeded, _DecimalIdStore)
    deep_id = seeded.create_conversation().id
    for public_root in (adapter.public(ROOT), adapter.public(deep_id)):
        found = adapter.get_conversation(public_root)
        assert found is not None and found.id == public_root
        _raises_invalid_uuid(
            lambda root=public_root: adapter.list_spawn_tree_usage(root, limit=10)
        )
        assert adapter.list_spawn_tree_usage_page(public_root, limit=10) is None
