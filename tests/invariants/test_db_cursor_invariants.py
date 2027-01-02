"""Paging a store read must return what reading it whole returns."""

from __future__ import annotations

from collections.abc import Hashable, Sequence
from typing import Any

import pytest

from omnigent.stores.workflow_store import WORKFLOW_PAGE_MAX, workflow_page_cursor
from tests.invariants import store_seeds as seeds
from tests.invariants.db_harness import (
    CursorPaginationContract,
    Page,
    assert_cursor_pagination_equivalence,
    walk_pages,
)

# Seven rows over three timestamps: pages of 1, 2 and 3 each split a tied group.
TIED_TIMES = [seeds.BASE_TIME + offset for offset in (0, 0, 0, 1, 1, 2, 2)]
_ALL = 100


def _paged_list_page(page: Any) -> Page:
    """Adapt a ``PagedList``: continue from its last ID while it reports more rows."""
    return [row.id for row in page.data], page.last_id if page.has_more else None


def _conversation_page(order: str) -> Any:
    def fetch(store: Any, cursor: str | None, page_size: int) -> Page:
        return _paged_list_page(
            store.list_conversations(limit=page_size, after=cursor, order=order)
        )

    return fetch


def _item_store(db_uri: str) -> Any:
    store = seeds.conversation_store(db_uri)
    store.conversation_id = store.create_conversation(title="target").id
    return store


def _item_page(order: str) -> Any:
    def fetch(store: Any, cursor: str | None, page_size: int) -> Page:
        return _paged_list_page(
            store.list_items(store.conversation_id, limit=page_size, after=cursor, order=order)
        )

    return fetch


def _inbox_page(store: Any, cursor: tuple[int, str] | None, page_size: int) -> Page:
    items, next_cursor = store.list_for_user(
        seeds.OWNER, statuses=frozenset({"unread", "read"}), after=cursor, limit=page_size
    )
    return [(item.created_at, item.id) for item in items], next_cursor


def _owner_task_page(store: Any, cursor: tuple[int, str] | None, page_size: int) -> Page:
    tasks, next_cursor, _scanned = store.list_owner_page(
        seeds.OWNER, after=cursor, limit=page_size
    )
    return [task.id for task in tasks], next_cursor


def _workflow_page(store: Any, cursor: str | None, page_size: int) -> Page:
    workflows, has_more = store.list_page(user_id=seeds.OWNER, limit=page_size, after=cursor)
    return [workflow.name for workflow in workflows], (
        workflow_page_cursor(workflows[-1]) if has_more else None
    )


def _workflow_page_by_id(store: Any, cursor: str | None, page_size: int) -> Page:
    """Page with the legacy cursor, the last workflow's ID."""
    workflows, has_more = store.list_page(user_id=seeds.OWNER, limit=page_size, after=cursor)
    names = [workflow.name for workflow in workflows]
    store.ids_by_name = {workflow.name: workflow.id for workflow in workflows}
    return names, workflows[-1].id if has_more else None


def _preference_page(store: Any, cursor: str | None, page_size: int) -> Page:
    page = store.read(user_id=seeds.OWNER, limit=page_size, cursor=cursor)
    return seeds.preference_page_keys(page), page.next_cursor


def _seed_workflows(store: Any) -> Sequence[Hashable]:
    return seeds.add_workflows(store, [f"flow-{name}" for name in "gacfbed"])


CURSOR_CONTRACTS = [
    CursorPaginationContract(
        name="conversation.list_conversations",
        setup_store=seeds.conversation_store,
        seed=lambda store: seeds.add_conversations(store, TIED_TIMES),
        full_list=lambda store: [row.id for row in store.list_conversations(limit=_ALL).data],
        fetch_page=_conversation_page("desc"),
        fetch_page_backward=_conversation_page("asc"),
        # Ties follow a per-database tiebreaker column, so only membership is known.
        seed_is_ordered=False,
    ),
    CursorPaginationContract(
        name="conversation.list_conversations.split_db",
        setup_store=seeds.split_conversation_store,
        seed=lambda store: seeds.add_conversations(store, TIED_TIMES),
        full_list=lambda store: [row.id for row in store.list_conversations(limit=_ALL).data],
        fetch_page=_conversation_page("desc"),
        fetch_page_backward=_conversation_page("asc"),
        seed_is_ordered=False,
    ),
    CursorPaginationContract(
        name="conversation.list_items",
        setup_store=_item_store,
        seed=lambda store: seeds.add_items(store, store.conversation_id, 7),
        full_list=lambda store: [
            item.id for item in store.list_items(store.conversation_id, limit=_ALL).data
        ],
        fetch_page=_item_page("asc"),
        fetch_page_backward=_item_page("desc"),
    ),
    CursorPaginationContract(
        name="inbox.list_for_user",
        setup_store=seeds.inbox_store,
        seed=lambda store: seeds.add_inbox_items(store, TIED_TIMES, statuses=("unread", "read")),
        full_list=lambda store: _inbox_page(store, None, _ALL)[0],
        fetch_page=_inbox_page,
    ),
    CursorPaginationContract(
        name="scheduled_task.list_owner_page",
        setup_store=seeds.scheduled_task_store,
        seed=lambda store: seeds.add_tasks(store, TIED_TIMES),
        full_list=lambda store: _owner_task_page(store, None, _ALL)[0],
        fetch_page=_owner_task_page,
    ),
    CursorPaginationContract(
        name="workflow.list_page",
        setup_store=seeds.workflow_store,
        seed=_seed_workflows,
        full_list=lambda store: _workflow_page(store, None, WORKFLOW_PAGE_MAX)[0],
        fetch_page=_workflow_page,
    ),
    CursorPaginationContract(
        name="workflow.list_page.id_cursor",
        setup_store=seeds.workflow_store,
        seed=_seed_workflows,
        full_list=lambda store: _workflow_page(store, None, WORKFLOW_PAGE_MAX)[0],
        fetch_page=_workflow_page_by_id,
    ),
    CursorPaginationContract(
        name="preference.read",
        setup_store=seeds.preference_store,
        seed=lambda store: seeds.add_preferences(store, 5, conflicts=2),
        full_list=lambda store: _preference_page(store, None, _ALL)[0],
        fetch_page=_preference_page,
        # Values page in storage-key order, a digest of the key.
        seed_is_ordered=False,
    ),
]
_BY_NAME = {contract.name: contract for contract in CURSOR_CONTRACTS}


@pytest.mark.parametrize("contract", CURSOR_CONTRACTS, ids=lambda contract: contract.name)
def test_paging_equals_reading_whole(contract: CursorPaginationContract, db_uri: str) -> None:
    reference = assert_cursor_pagination_equivalence(contract, db_uri)
    assert len(reference) == 7


@pytest.mark.parametrize("contract", CURSOR_CONTRACTS, ids=lambda contract: contract.name)
def test_empty_read_ends_without_a_cursor(contract: CursorPaginationContract, db_uri: str) -> None:
    store = contract.setup_store(db_uri)
    assert list(contract.full_list(store)) == []
    for fetch in filter(None, (contract.fetch_page, contract.fetch_page_backward)):
        for page_size in contract.page_sizes:
            assert fetch(store, None, page_size) == ([], None)


def test_registry_covers_each_core_store() -> None:
    covered = {contract.name.split(".")[0] for contract in CURSOR_CONTRACTS}
    assert covered == {"preference", "conversation", "inbox", "scheduled_task", "workflow"}
    assert len(_BY_NAME) == len(CURSOR_CONTRACTS)


def test_tied_timestamps_page_in_id_order(db_uri: str) -> None:
    """Rows sharing a timestamp are ordered by ID, so a cursor between them is exact."""
    inbox = seeds.inbox_store(db_uri)
    seeded = seeds.add_inbox_items(inbox, TIED_TIMES, statuses=("unread", "read"))
    walked = walk_pages(
        lambda cursor, size: _inbox_page(inbox, cursor, size), 1, expected_rows=len(seeded)
    )
    assert walked == sorted(seeded, reverse=True)
    assert len({created_at for created_at, _item_id in walked}) == 3


def test_walk_rejects_duplicates_skips_and_endless_cursors() -> None:
    """The walker fails on each kind of broken pager, so a passing contract means something."""
    rows = list(range(5))

    def offset_pager(step: int) -> Any:
        def fetch(cursor: int | None, page_size: int) -> Page:
            start = cursor or 0
            page = rows[start : start + page_size]
            return page, start + step if start + page_size < len(rows) else None

        return fetch

    assert walk_pages(offset_pager(2), 2, expected_rows=5) == rows
    assert walk_pages(offset_pager(1), 2, expected_rows=5) != rows  # repeats rows
    assert walk_pages(offset_pager(3), 2, expected_rows=5) != rows  # skips rows
    with pytest.raises(AssertionError, match="did not end"):
        walk_pages(lambda _cursor, size: (rows[:size], 0), 2, expected_rows=5)
    with pytest.raises(AssertionError, match="exceeds limit"):
        walk_pages(lambda _cursor, _size: (rows, None), 2, expected_rows=5)
