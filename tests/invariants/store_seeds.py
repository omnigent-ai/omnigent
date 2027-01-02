"""Build the five core stores and seed their rows for the invariant suites.

Target rows go through each store's public write API. Bulk rows are copies of
one such row with a few columns replaced, written straight to the table.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationItem,
    SqlInboxItem,
    SqlPreference,
    SqlScheduledTask,
    SqlWorkflow,
)
from omnigent.db.enum_codecs import encode_inbox_item_status, encode_scheduled_task_state
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import MessageData, NewConversationItem
from omnigent.preference_sync import PreferenceMutation, PreferencePage
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.inbox_item_store import NewInboxItem
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.preference_store.sqlalchemy_store import SqlAlchemyPreferenceStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.workflow_store import WorkflowStore
from tests.invariants.db_harness import insert_row_copies

OWNER = "alice"
OTHER_OWNER = "bob"
OTHER_WORKSPACE = 17
BASE_TIME = 1_700_000_000
AGENT_ID = "a" * 32
SOURCE_SESSION_ID = "5" * 32
WORKFLOW_STEPS = [{"id": "build", "name": "Build"}]


def row_id(group: int, index: int) -> str:
    """A deterministic 32-hex row ID, unique per ``(group, index)``."""
    return uuid.UUID(int=(group << 64) + index + 1).hex


# ── Preferences ──────────────────────────────────────────────────────────────


def preference_store(db_uri: str) -> SqlAlchemyPreferenceStore:
    """A preference store on *db_uri*."""
    return SqlAlchemyPreferenceStore(db_uri, authority_id="invariants")


def _plugin_mutation(
    store: SqlAlchemyPreferenceStore, name: str, value: bool
) -> PreferenceMutation:
    return PreferenceMutation(
        protocol_version=1,
        identity=store.identity(OWNER),
        operation_id=uuid.uuid4(),
        installation_id="laptop",
        key={"kind": "plugin", "name": {"ecosystem": "claude", "source": "test", "name": name}},
        expected_version=0,
        value=value,
    )


def add_preferences(
    store: SqlAlchemyPreferenceStore, count: int, *, conflicts: int = 0
) -> list[tuple[str, str]]:
    """Save *count* plugin preferences for the owner, the first *conflicts* contested.

    :returns: One ``("value", plugin name)`` key per preference and one
        ``("conflict", operation ID)`` key per stored conflict, unordered.
    """
    keys = []
    for index in range(count):
        name = f"plugin-{index}"
        store.apply(_plugin_mutation(store, name, False), user_id=OWNER)
        keys.append(("value", name))
        if index < conflicts:
            stale = _plugin_mutation(store, name, True)
            assert store.apply(stale, user_id=OWNER).status == "conflict"
            keys.append(("conflict", str(stale.operation_id)))
    return keys


def preference_page_keys(page: PreferencePage) -> list[tuple[str, str]]:
    """Keys of one page in the order the store pages them: conflicts, then values."""
    return [
        *(("conflict", str(conflict.operation_id)) for conflict in page.conflicts),
        *(("value", entry.key.name.name) for entry in page.entries),
    ]


def add_preference_noise(store: SqlAlchemyPreferenceStore, start: int, count: int) -> None:
    """Add retry receipts for the owner and saved values in other scopes."""
    rows = []
    for index in range(start, start + count):
        scope = index % 3
        rows.append(
            {
                "workspace_id": OTHER_WORKSPACE if scope == 2 else 0,
                "user_id": OTHER_OWNER if scope == 1 else OWNER,
                "key": f"shared.v1.receipt.{index:032x}"
                if scope == 0
                else f"shared.v1.value.{index:064x}",
                "value": "unused payload",
            }
        )
    with store._engine.begin() as connection:
        connection.execute(sa.insert(SqlPreference.__table__), rows)


# ── Conversations ────────────────────────────────────────────────────────────


def conversation_store(db_uri: str) -> SqlAlchemyConversationStore:
    """A conversation store keeping every table in *db_uri*."""
    return SqlAlchemyConversationStore(db_uri)


def split_conversation_store(db_uri: str) -> SqlAlchemyConversationStore:
    """A conversation store keeping conversations and items in a second SQLite file."""
    if not db_uri.startswith("sqlite:///"):
        pytest.skip("the split-database layout is exercised on SQLite files only")
    store = SqlAlchemyConversationStore(db_uri, db_uri.removesuffix(".db") + "-conversations.db")
    assert store._conv_engine is not store._engine
    return store


def conversation_engines(store: SqlAlchemyConversationStore) -> list[sa.Engine]:
    """Both engines of a conversation store; one entry twice in single-database mode."""
    return [store._engine, store._conv_engine]


def add_conversations(
    store: SqlAlchemyConversationStore,
    timestamps: Iterable[int],
    *,
    agent_id: str | None = None,
) -> list[str]:
    """Create one conversation per timestamp, in order, and return their IDs.

    :param timestamps: ``created_at`` and ``updated_at`` of each conversation;
        repeat a value to tie rows on the sort column.
    """
    ids = []
    for timestamp in timestamps:
        conversation = store.create_conversation(title="target", agent_id=agent_id)
        with store._conv_engine.begin() as connection:
            connection.execute(
                sa.update(SqlConversation.__table__)
                .where(SqlConversation.id == conversation.id)
                .values(created_at=timestamp, updated_at=timestamp)
            )
        ids.append(conversation.id)
    return ids


def add_conversation_noise(
    store: SqlAlchemyConversationStore, start: int, count: int, *, like: str
) -> None:
    """Add archived conversations, and active ones in another workspace, copied from *like*."""
    overrides = []
    for index in range(start, start + count):
        new_id = row_id(1, index)
        overrides.append(
            {
                "id": new_id,
                "root_conversation_id": new_id,
                "title": "noise",
                "created_at": BASE_TIME + 10_000 + index,
                "updated_at": BASE_TIME + 10_000 + index,
                "archived": index % 4 != 3,
                "workspace_id": OTHER_WORKSPACE if index % 4 == 3 else 0,
            }
        )
    insert_row_copies(
        store._conv_engine, SqlConversation.__table__, SqlConversation.id == like, overrides
    )


def add_items(store: SqlAlchemyConversationStore, conversation_id: str, count: int) -> list[str]:
    """Append *count* messages to a conversation and return their IDs in position order."""
    items = store.append(
        conversation_id,
        [
            NewConversationItem(
                type="message",
                response_id=f"resp_{index}",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
            for index in range(count)
        ],
    )
    return [item.id for item in items]


def add_item_noise(
    store: SqlAlchemyConversationStore, start: int, count: int, *, like: str
) -> None:
    """Add items to other conversations, 100 per conversation, copied from item *like*."""
    overrides = [
        {
            "id": row_id(2, index),
            "conversation_id": row_id(3, index // 100),
            "position": index % 100,
        }
        for index in range(start, start + count)
    ]
    insert_row_copies(
        store._conv_engine,
        SqlConversationItem.__table__,
        SqlConversationItem.id == like,
        overrides,
    )


# ── Inbox ────────────────────────────────────────────────────────────────────


def inbox_store(db_uri: str) -> SqlAlchemyInboxItemStore:
    """An inbox store on *db_uri*."""
    return SqlAlchemyInboxItemStore(db_uri)


def add_inbox_rows(store: SqlAlchemyInboxItemStore, rows: Iterable[Mapping[str, Any]]) -> None:
    """Add inbox items, each a set of replaced columns over one stored template item.

    The template is created on first use and stays dismissed under another owner.
    """
    template_key = "server:invariants-template"
    if store.get_by_dedupe_key(OTHER_OWNER, template_key) is None:
        store.create_with_result(
            NewInboxItem(
                user_id=OTHER_OWNER,
                source_session_id=SOURCE_SESSION_ID,
                agent_id=AGENT_ID,
                kind="followup",
                title="Ramp up the flag",
                body_md="The change merged yesterday.",
                links=[],
                actions=[],
                media=[],
                primary_link=None,
                topic="rampup-flag",
                dedupe_key=template_key,
            )
        )
    insert_row_copies(
        store._engine,
        SqlInboxItem.__table__,
        sa.and_(SqlInboxItem.user_id == OTHER_OWNER, SqlInboxItem.dedupe_key == template_key),
        [{"dedupe_key": f"v1:{row['id']}", **row} for row in rows],
    )


def add_inbox_items(
    store: SqlAlchemyInboxItemStore, timestamps: Iterable[int], *, statuses: Iterable[str]
) -> list[tuple[int, str]]:
    """Add the owner's items and return their ``(created_at, id)`` keys, newest first.

    :param statuses: Statuses cycled over the items, e.g. ``("unread", "read")``.
    """
    cycle = list(statuses)
    rows = [
        {
            "id": row_id(4, index),
            "user_id": OWNER,
            "created_at": timestamp,
            "status": encode_inbox_item_status(cycle[index % len(cycle)]),
        }
        for index, timestamp in enumerate(timestamps)
    ]
    add_inbox_rows(store, rows)
    return sorted(((row["created_at"], row["id"]) for row in rows), reverse=True)


def add_inbox_noise(store: SqlAlchemyInboxItemStore, start: int, count: int) -> None:
    """Add the owner's dismissed items and unread items in other scopes."""
    rows = []
    for index in range(start, start + count):
        scope = index % 3
        rows.append(
            {
                "id": row_id(5, index),
                "workspace_id": OTHER_WORKSPACE if scope == 2 else 0,
                "user_id": OTHER_OWNER if scope == 1 else OWNER,
                "status": encode_inbox_item_status("dismissed" if scope == 0 else "unread"),
                "created_at": BASE_TIME + 10_000 + index,
            }
        )
    add_inbox_rows(store, rows)


# ── Scheduled tasks ──────────────────────────────────────────────────────────


def scheduled_task_store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    """A scheduled-task store on *db_uri*."""
    return SqlAlchemyScheduledTaskStore(db_uri)


def add_task_rows(store: SqlAlchemyScheduledTaskStore, rows: Iterable[Mapping[str, Any]]) -> None:
    """Add scheduled tasks, each a set of replaced columns over one stored template task.

    The template is created on first use: a paused task in another workspace.
    """
    template_id = row_id(6, 0)
    with store._engine.connect() as connection:
        exists = connection.execute(
            sa.select(SqlScheduledTask.id).where(SqlScheduledTask.id == template_id)
        ).first()
    if exists is None:
        store.create(template_id, "template", "prompt", "FREQ=DAILY", OTHER_OWNER, AGENT_ID, "UTC")
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(SqlScheduledTask.__table__)
                .where(SqlScheduledTask.id == template_id)
                .values(
                    workspace_id=OTHER_WORKSPACE,
                    state=encode_scheduled_task_state("paused"),
                    next_run_at=None,
                )
            )
    insert_row_copies(
        store._engine, SqlScheduledTask.__table__, SqlScheduledTask.id == template_id, rows
    )


def add_tasks(
    store: SqlAlchemyScheduledTaskStore,
    timestamps: Iterable[int],
    *,
    next_run_at: int | None = None,
) -> list[str]:
    """Add the owner's active tasks and return their IDs in ``(created_at, id)`` order."""
    rows = [
        {
            "id": row_id(7, index),
            "workspace_id": 0,
            "user_id": OWNER,
            "name": f"task-{index}",
            "state": encode_scheduled_task_state("active"),
            "created_at": timestamp,
            "next_run_at": next_run_at,
        }
        for index, timestamp in enumerate(timestamps)
    ]
    add_task_rows(store, rows)
    return [row["id"] for row in sorted(rows, key=lambda row: (row["created_at"], row["id"]))]


def add_owner_task_noise(store: SqlAlchemyScheduledTaskStore, start: int, count: int) -> None:
    """Add active tasks owned by someone else or living in another workspace."""
    add_task_rows(
        store,
        [
            {
                "id": row_id(8, index),
                "workspace_id": OTHER_WORKSPACE if index % 2 else 0,
                "user_id": OWNER if index % 2 else OTHER_OWNER,
                "state": encode_scheduled_task_state("active"),
                "created_at": BASE_TIME - 10_000 + index,
            }
            for index in range(start, start + count)
        ],
    )


def add_due_task_noise(
    store: SqlAlchemyScheduledTaskStore, start: int, count: int, *, now: int
) -> None:
    """Add tasks that are not due: paused, completed, or scheduled after *now*."""
    rows = []
    for index in range(start, start + count):
        kind = index % 3
        rows.append(
            {
                "id": row_id(9, index),
                "workspace_id": 0,
                "user_id": OTHER_OWNER,
                "state": encode_scheduled_task_state(("paused", "completed", "active")[kind]),
                "next_run_at": now + 1 + index if kind == 2 else now - 10_000 - index,
                "created_at": BASE_TIME + index,
            }
        )
    add_task_rows(store, rows)


# ── Workflows ────────────────────────────────────────────────────────────────


def workflow_store(db_uri: str) -> WorkflowStore:
    """A workflow store on *db_uri*."""
    return WorkflowStore(db_uri)


def workflow_engine(store: WorkflowStore) -> sa.Engine:
    """The engine a workflow store reads through."""
    return get_or_create_engine(store.storage_location)


def add_workflows(store: WorkflowStore, names: Iterable[str]) -> list[str]:
    """Save the owner's workflows and return their names in page order."""
    saved = [
        store.create(
            user_id=OWNER, name=name, description=f"Run {name}.", steps=WORKFLOW_STEPS
        ).name
        for name in names
    ]
    return sorted(saved)


def add_workflow_noise(store: WorkflowStore, start: int, count: int, *, like: str) -> None:
    """Add workflows owned by someone else or in another workspace, copied from name *like*."""
    overrides = [
        {
            "id": row_id(10, index),
            "workspace_id": OTHER_WORKSPACE if index % 2 else 0,
            "user_id": OWNER if index % 2 else OTHER_OWNER,
            "name": f"noise-{index:06d}",
        }
        for index in range(start, start + count)
    ]
    insert_row_copies(
        workflow_engine(store),
        SqlWorkflow.__table__,
        sa.and_(SqlWorkflow.user_id == OWNER, SqlWorkflow.name == like),
        overrides,
    )
