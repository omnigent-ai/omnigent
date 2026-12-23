"""
Tests for the ``conversation_labels`` table + store API
(POLICIES.md §6, Phase 1 of the guardrails implementation).

Covers the store-level contract (CRUD, batched UPSERT
semantics, survival across conversation_items compaction,
cascade delete). Schema validation (``values`` / ``monotonic``
checks) lives in the runtime engine, not the store — those
tests land in Phase 3+.
"""

from __future__ import annotations

import functools
import itertools
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.entities import (
    Conversation,
    MessageData,
    NewConversationItem,
    PagedList,
)
from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY, ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests._helpers.statements import is_write_statement, recorded_statements

# ── Happy-path CRUD ────────────────────────────────────


def test_new_conversation_has_empty_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fresh conversation has no labels — empty dict, not
    None. If this regresses, downstream code that iterates
    ``conv.labels.items()`` would crash instead of no-op."""
    conv = conversation_store.create_conversation()
    got = conversation_store.get_conversation(conv.id)
    # Exact equality (not truthiness) — regression guard
    # against returning None or sentinel.
    assert got is not None
    assert got.labels == {}


def test_set_labels_persists_values(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Batched UPSERT writes every key; subsequent get reads
    them back. If this fails, the dialect-aware UPSERT path
    isn't running."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(
        conv.id,
        {"integrity": "1", "sensitivity": "public"},
    )
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # Both keys must be present with exact values — the
    # assertion proves the string coercion + UPSERT round-
    # tripped without corrupting either payload.
    assert got.labels == {"integrity": "1", "sensitivity": "public"}


def test_set_labels_overwrites_existing(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Second set_labels on the same key overwrites rather
    than errors or appends. Overwrite semantics are required
    by POLICIES.md §4 last-writer-wins composition."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    conversation_store.set_labels(conv.id, {"integrity": "0"})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # The later "0" won; if this reads "1", overwrite
    # semantics broke and the UPSERT turned into INSERT-only.
    assert got.labels == {"integrity": "0"}


def test_set_labels_leaves_unmentioned_keys_untouched(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Keys not in the current update remain unchanged.
    If this regresses (e.g. a DELETE+INSERT implementation),
    every ``set_labels`` call would clobber the full state."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1", "sensitivity": "public"})
    # Only update integrity; sensitivity must survive.
    conversation_store.set_labels(conv.id, {"integrity": "0"})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # sensitivity still has its original value = proof the
    # UPSERT touched only the keys in the update dict.
    assert got.labels == {"integrity": "0", "sensitivity": "public"}


def test_set_labels_empty_dict_is_noop(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Empty update is a no-op: no transaction, no state
    change. Guards against accidentally erasing labels when
    a policy returns no writes."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"x": "1"})
    conversation_store.set_labels(conv.id, {})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    assert got.labels == {"x": "1"}


def test_set_labels_clamps_overlong_value_to_column_width(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Values longer than the column width are clamped at the store
    chokepoint so no writer can raise ``DataError`` on PostgreSQL.

    SQLite (used here) doesn't enforce ``VARCHAR`` length, so this proves
    the Python-side clamp in ``_upsert_labels`` — not the DB — does the
    trimming, which is exactly what protects the Postgres production path.
    """
    from omnigent.db.db_models import LABEL_VALUE_MAX_LEN

    conv = conversation_store.create_conversation()
    overlong = "z" * (LABEL_VALUE_MAX_LEN + 50)
    conversation_store.set_labels(conv.id, {"omnigent.last_task_error_message": overlong})
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    stored = got.labels["omnigent.last_task_error_message"]
    assert len(stored) == LABEL_VALUE_MAX_LEN
    # Head preserved (the clamp keeps the front, not a tail or empty string).
    assert stored == overlong[:LABEL_VALUE_MAX_LEN]
    # Every label writer (client ``body.labels`` on create, policy writes,
    # session error labels) funnels through ``_upsert_labels``, so clamping
    # here is the single guarantee that the column can never overflow.


def test_set_labels_many_keys_atomic(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """All keys land in a single transaction. Concurrent
    readers should never see a partial write (not tested
    directly here — see concurrency test in Phase 2).
    Covers: N > 2 keys upserted together."""
    conv = conversation_store.create_conversation()
    updates = {f"key_{i}": str(i) for i in range(20)}
    conversation_store.set_labels(conv.id, updates)
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # All 20 keys present — partial commits would leave some
    # missing; transaction rollback would leave none.
    assert got.labels == updates


# ── Survival across conversation_items churn ───────────


def test_labels_survive_item_appends(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Appending conversation_items does not touch labels.
    If this fails, a label set in turn 1 would vanish when
    the agent replies in turn 2 — critical invariant."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    # Simulate a few turns of conversation.
    for i in range(5):
        conversation_store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"resp_{i}",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": f"turn {i}"}],
                    ),
                ),
            ],
        )
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # Label state unchanged after 5 appends — the two tables
    # are truly independent.
    assert got.labels == {"integrity": "1"}


def test_labels_survive_item_compaction_proxy(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Deleting (not re-appending) all conversation_items
    leaves labels intact. This is the Phase 1 proxy for
    POLICIES.md §6.3 compaction-survival: compaction
    rewrites items (effectively DELETE + INSERT), so
    verifying labels survive a bulk item delete is the
    same property at a lower layer.

    If this fails, ``conversation_labels`` has a
    non-obvious dependency on item rows — a hidden trigger,
    a cascade pointed the wrong way, or someone routed
    ``delete_items`` through the label table by mistake.
    """
    from omnigent.db.db_models import SqlConversationItem

    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1", "confidentiality": "0"})
    # Add items, then nuke them to simulate compaction.
    conversation_store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_0",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "content"}],
                ),
            ),
        ],
    )
    # Raw-SQL delete through the store's engine — matches
    # what a compaction implementation would do, minus the
    # summary-item replacement. Using the store's internal
    # session for test plumbing only; production code should
    # not reach past the public API.
    from sqlalchemy import delete

    with conversation_store._session("test_setup") as session:
        session.execute(
            delete(SqlConversationItem).where(
                SqlConversationItem.conversation_id == conv.id,
            )
        )
    got = conversation_store.get_conversation(conv.id)
    assert got is not None
    # Labels persisted across the item-table wipe — matches
    # the §6.3 guarantee.
    assert got.labels == {"integrity": "1", "confidentiality": "0"}


# ── Cascade delete ─────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_conversation_cascades_to_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """When the conversation goes away, its labels go too
    (FK ON DELETE CASCADE). Without cascade, the labels
    table would accumulate orphaned rows forever."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    # Pre-condition: label is present.
    assert (conversation_store.get_conversation(conv.id) or conv).labels == {
        "integrity": "1",
    }
    # Act: delete the conversation (async, returns True on
    # existence).
    deleted = await conversation_store.delete_conversation(conv.id)
    assert deleted is True
    # Post-condition: no conversation → no labels to fetch.
    # We verify via a direct count rather than reading via
    # get_conversation (which now returns None and gives us
    # no label snapshot).
    from sqlalchemy import func, select

    from omnigent.db.db_models import SqlConversationLabel

    with conversation_store._session("test_setup") as session:
        count = session.execute(
            select(func.count())
            .select_from(SqlConversationLabel)
            .where(
                SqlConversationLabel.conversation_id == conv.id,
            )
        ).scalar()
    # FK cascade dropped the rows along with the parent; if
    # this reads > 0, the FK was not declared ON DELETE
    # CASCADE (see the migration).
    assert count == 0


# ── Isolation across conversations ─────────────────────


def test_labels_isolated_across_conversations(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Writes on one conversation do not leak to another.
    Guards against a missing ``conversation_id`` filter in
    either the read path or the write path."""
    a = conversation_store.create_conversation()
    b = conversation_store.create_conversation()
    conversation_store.set_labels(a.id, {"integrity": "0"})
    conversation_store.set_labels(b.id, {"integrity": "1"})
    got_a = conversation_store.get_conversation(a.id)
    got_b = conversation_store.get_conversation(b.id)
    assert got_a is not None and got_b is not None
    # Each conversation has its own label state — proves
    # both SELECT and UPSERT filter by conversation_id.
    assert got_a.labels == {"integrity": "0"}
    assert got_b.labels == {"integrity": "1"}


# ── get_conversation semantics ─────────────────────────


def test_get_conversation_missing_returns_none(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """get_conversation on a non-existent ID returns None,
    not a zero-value Conversation. Must not attempt the
    label fetch for a missing parent (no SELECT error)."""
    got = conversation_store.get_conversation("1d0b12236c77f69f5073a53583de1a3f")
    assert got is None


# ── list_conversations + update_conversation parity ──


def test_list_conversations_populates_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """`list_conversations` populates the `labels` field on
    each returned Conversation. Without this, UI code paging
    through conversations would see empty labels where they
    exist (silent data loss). Verifies the bulk-fetch path."""
    a = conversation_store.create_conversation()
    b = conversation_store.create_conversation()
    c = conversation_store.create_conversation()
    conversation_store.set_labels(a.id, {"integrity": "0"})
    conversation_store.set_labels(c.id, {"confidentiality": "1"})
    # b has no labels.
    page = conversation_store.list_conversations(limit=10)
    by_id = {conv.id: conv for conv in page.data}
    # Every returned conversation has its labels populated
    # correctly; conversations with no labels get empty
    # dicts (not None). Proves the bulk fetcher handles
    # sparse label rows.
    assert by_id[a.id].labels == {"integrity": "0"}
    assert by_id[b.id].labels == {}
    assert by_id[c.id].labels == {"confidentiality": "1"}


def test_update_conversation_returns_labels(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """After update_conversation, the returned Conversation
    has labels populated — parity with get_conversation.
    Callers mixing update_conversation and label inspection
    must not get stale empty labels."""
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"integrity": "1"})
    updated = conversation_store.update_conversation(conv.id, title="Renamed")
    assert updated is not None
    assert updated.title == "Renamed"
    # Proves the label fetch runs in the update path too —
    # not just in get_conversation.
    assert updated.labels == {"integrity": "1"}


# ── Caller-supplied updated_at ─────────────────────────


def test_set_labels_honors_caller_timestamp(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """When the caller passes an explicit `updated_at`, the
    store records that exact value. Required for the policy
    engine to align audit timestamps with evaluation time
    rather than wall-clock drift between evaluate() and the
    DB write (POLICIES.md §6.3).

    If this regresses, the timestamp would come from
    `now_epoch()` regardless, and replay / audit would
    show inconsistent stamps.
    """
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationLabel

    conv = conversation_store.create_conversation()
    caller_stamp = 1_700_000_042  # arbitrary historical epoch
    conversation_store.set_labels(conv.id, {"integrity": "1"}, updated_at=caller_stamp)
    with conversation_store._session("test_setup") as session:
        row = session.execute(
            select(SqlConversationLabel.updated_at).where(
                SqlConversationLabel.conversation_id == conv.id,
                SqlConversationLabel.key == "integrity",
            )
        ).scalar()
    # Store persisted the caller's timestamp verbatim — if
    # this shows `now_epoch()`, the override isn't wired.
    assert row == caller_stamp


def test_upsert_refreshes_timestamp_on_overwrite(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """UPSERT must refresh the timestamp column on re-write
    even when the value is unchanged — matches the
    SqlConversationLabel docstring invariant + POLICIES.md
    audit requirement. Using caller-supplied timestamps to
    deterministically prove the refresh (wall-clock epoch-
    second resolution would let a broken UPSERT pass this
    test if both writes landed in the same second).

    If this regresses, the ``on_conflict_do_update`` ``set_``
    clause dropped ``updated_at`` and old stamps would
    persist forever — audit timelines would silently skew.
    """
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationLabel

    conv = conversation_store.create_conversation()
    # Two deliberate timestamps far enough apart that any
    # bug failing to update `updated_at` would leave the
    # earlier value behind.
    first_stamp = 1_700_000_000
    second_stamp = 1_700_000_999
    conversation_store.set_labels(
        conv.id,
        {"x": "1"},
        updated_at=first_stamp,
    )
    conversation_store.set_labels(
        conv.id,
        {"x": "2"},
        updated_at=second_stamp,
    )
    with conversation_store._session("test_setup") as session:
        stamp = session.execute(
            select(SqlConversationLabel.updated_at).where(
                SqlConversationLabel.conversation_id == conv.id,
                SqlConversationLabel.key == "x",
            )
        ).scalar()
    # Must be the LATER stamp — proves UPSERT updated both
    # `value` and `updated_at`. If this reads first_stamp,
    # the `set_` clause forgot `updated_at`.
    assert stamp == second_stamp


def _label_stamps(store: SqlAlchemyConversationStore, conversation_id: str) -> dict[str, int]:
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationLabel

    with store._session("test_setup") as session:
        rows = session.execute(
            select(SqlConversationLabel.key, SqlConversationLabel.updated_at).where(
                SqlConversationLabel.conversation_id == conversation_id
            )
        ).all()
    return dict(rows)


@pytest.mark.parametrize("force_read_first", [False, True])
def test_set_labels_skips_unchanged_values(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    force_read_first: bool,
) -> None:
    """Unchanged keys are neither rewritten nor restamped, and changed keys land
    in one UPSERT. SQLite and PostgreSQL filter inside that UPSERT; MySQL reads
    the keys once first (forced here to cover it on any database) and skips
    the write when nothing changed."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    if force_read_first:
        monkeypatch.setattr(
            sqlalchemy_store, "_upsert_skips_unchanged_rows", lambda _dialect: False
        )
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(conv.id, {"a": "1", "b": "1"}, updated_at=100)
    reads_first = not sqlalchemy_store._upsert_skips_unchanged_rows(
        conversation_store._conv_engine.dialect.name
    )

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        conversation_store.set_labels(conv.id, {"a": "1", "b": "1"}, updated_at=200)
    label_statements = [sql for sql in statements if "conversation_labels" in sql]
    assert len(label_statements) == 1
    assert any(is_write_statement(sql) for sql in label_statements) is not reads_first
    assert _label_stamps(conversation_store, conv.id) == {"a": 100, "b": 100}

    with recorded_statements(engines=[conversation_store._conv_engine]) as statements:
        conversation_store.set_labels(conv.id, {"a": "1", "b": "2", "c": "3"}, updated_at=300)
    label_statements = [sql for sql in statements if "conversation_labels" in sql]
    assert len(label_statements) == (2 if reads_first else 1)
    assert sum(is_write_statement(sql) for sql in label_statements) == 1
    assert _label_stamps(conversation_store, conv.id) == {"a": 100, "b": 300, "c": 300}
    assert conversation_store.get_labels(conv.id, ("a", "b", "c")) == {
        "a": "1",
        "b": "2",
        "c": "3",
    }

    # Case and trailing-space changes are changes, even under collations that ignore them.
    conversation_store.set_labels(conv.id, {"case": "a", "pad": "a"}, updated_at=400)
    conversation_store.set_labels(conv.id, {"case": "A", "pad": "a "}, updated_at=500)
    conversation_store.set_labels(conv.id, {"case": "A", "pad": "a "}, updated_at=600)
    stamps = _label_stamps(conversation_store, conv.id)
    assert (stamps["case"], stamps["pad"]) == (500, 500)
    assert conversation_store.get_labels(conv.id, ("case", "pad")) == {"case": "A", "pad": "a "}


def test_set_labels_restamps_keys_read_as_event_times(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Interruption time and pending scheduled-run staleness read the row
    timestamp, so repeating those values must still refresh it."""
    from omnigent.stores.conversation_store import SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX

    pending_key = SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + "run_1"
    updates = {"omnigent.last_task_error_code": "runner_disconnected", pending_key: "[]"}
    conv = conversation_store.create_conversation()
    # The prefix match is case-sensitive, so a lookalike key is an ordinary label.
    lookalike_key = SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX.upper() + "run_2"
    updates[lookalike_key] = "[]"
    conversation_store.set_labels(conv.id, updates, updated_at=100)
    conversation_store.set_labels(conv.id, updates, updated_at=200)
    assert _label_stamps(conversation_store, conv.id) == {
        "omnigent.last_task_error_code": 200,
        pending_key: 200,
        lookalike_key: 100,
    }
    assert conversation_store.get_session_interruption_time(conv.id) == 200


def test_label_upsert_statement_uses_mysql_duplicate_key_update() -> None:
    """MySQL gets one multi-row ``INSERT ... ON DUPLICATE KEY UPDATE`` that
    compares bytes at write time, keeping the stamp of rows whose value is unchanged."""
    from sqlalchemy.dialects import mysql

    from omnigent.stores.conversation_store.sqlalchemy_store import _label_upsert_statement

    rows = [
        {"workspace_id": 0, "conversation_id": "a" * 32, "key": key, "value": "v", "updated_at": 1}
        for key in ("x", "y")
    ]
    sql = str(_label_upsert_statement("mysql", rows).compile(dialect=mysql.dialect()))
    assert sql == (
        "INSERT INTO conversation_labels (workspace_id, conversation_id, `key`, value, updated_at)"
        " VALUES (%s, %s, %s, %s, %s), (%s, %s, %s, %s, %s)"
        " ON DUPLICATE KEY UPDATE updated_at = CASE WHEN"
        " (CAST(conversation_labels.value AS BINARY) = CAST(VALUES(value) AS BINARY)"
        " AND NOT (CAST(conversation_labels.`key` AS BINARY) = CAST(%s AS BINARY)"
        " OR CAST(substr(conversation_labels.`key`, %s, %s) AS BINARY) = CAST(%s AS BINARY)))"
        " THEN conversation_labels.updated_at ELSE VALUES(updated_at) END,"
        " value = VALUES(value)"
    )


def test_label_batch_is_not_split_by_a_write_after_its_read(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch whose read predates another writer's commit still writes every
    key, so fields from two different batches never mix."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    conv = conversation_store.create_conversation()
    first = {"error.code": "A", "error.title": ""}
    conversation_store.set_labels(conv.id, first, updated_at=100)
    conversation_store.set_labels(conv.id, {"error.code": "C", "error.title": "C"}, updated_at=200)
    # Replay the read taken before the other writer committed.
    monkeypatch.setattr(sqlalchemy_store, "_upsert_skips_unchanged_rows", lambda _dialect: False)
    monkeypatch.setattr(sqlalchemy_store, "_stored_label_values", lambda *_args: first)
    conversation_store.set_labels(conv.id, {"error.code": "B", "error.title": ""}, updated_at=300)
    assert conversation_store.get_labels(conv.id, ("error.code", "error.title")) == {
        "error.code": "B",
        "error.title": "",
    }
    assert _label_stamps(conversation_store, conv.id) == {"error.code": 300, "error.title": 300}


def test_archive_stamps_archived_at_once_and_clears_on_unarchive(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Archiving records the archive time under
    ``ARCHIVED_AT_LABEL_KEY``; a redundant re-archive must NOT
    rewrite it (that would restart the retention clock, so an
    expired session could never age out), and unarchiving deletes
    it so a later re-archive starts a fresh clock."""
    conv = conversation_store.create_conversation()
    fresh = conversation_store.get_conversation(conv.id)
    assert fresh is not None
    assert ARCHIVED_AT_LABEL_KEY not in fresh.labels

    conversation_store.update_conversation(conv.id, archived=True)
    archived = conversation_store.get_conversation(conv.id)
    assert archived is not None
    assert int(archived.labels[ARCHIVED_AT_LABEL_KEY]) > 0

    # Rewind the stamp to a known old value, then re-archive an
    # already-archived session: the stamp must survive untouched.
    # Asserting against a planted value rather than comparing two
    # real timestamps, which share a second and would match even
    # if the code did overwrite.
    conversation_store.set_labels(conv.id, {ARCHIVED_AT_LABEL_KEY: "1000"})
    conversation_store.update_conversation(conv.id, archived=True)
    again = conversation_store.get_conversation(conv.id)
    assert again is not None
    assert again.labels[ARCHIVED_AT_LABEL_KEY] == "1000"

    conversation_store.update_conversation(conv.id, archived=False)
    restored = conversation_store.get_conversation(conv.id)
    assert restored is not None
    assert ARCHIVED_AT_LABEL_KEY not in restored.labels


def test_fork_does_not_inherit_archived_at_label(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork is born unarchived, so it must not carry the source's
    archive time: a stale inherited stamp would make a never-archived
    clone look retention-expired the moment it is archived."""
    source = conversation_store.create_conversation()
    conversation_store.update_conversation(source.id, archived=True)
    archived = conversation_store.get_conversation(source.id)
    assert archived is not None
    assert ARCHIVED_AT_LABEL_KEY in archived.labels

    fork = conversation_store.fork_conversation(source.id)
    forked = conversation_store.get_conversation(fork.id)
    assert forked is not None
    assert ARCHIVED_AT_LABEL_KEY not in forked.labels


def test_fork_does_not_inherit_the_source_turn_actor(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A fork's turns stamp their own actor, so the source's current-turn
    actor must not move to the fork's labels."""
    source = conversation_store.create_conversation()
    conversation_store.set_labels(source.id, {"omnigent.turn_actor": "editor@example.com"})

    fork = conversation_store.fork_conversation(source.id)
    forked = conversation_store.get_conversation(fork.id)
    assert forked is not None
    assert "omnigent.turn_actor" not in (forked.labels or {})


def test_label_reads_use_exact_projection(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    conv = conversation_store.create_conversation()
    conversation_store.set_labels(
        conv.id, {"slot.a": "a", "slot.b": "b", "slot.c": "c", "other": "x"}
    )
    assert conversation_store.get_conversation(conv.id, label_keys=("other",)).labels == {
        "other": "x"
    }
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        assert conversation_store.get_labels(conv.id, ("slot.a", "slot.c")) == {
            "slot.a": "a",
            "slot.c": "c",
        }
        assert conversation_store.get_labels(conv.id, ()) == {}
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)
    assert len(queries) == 1


def test_label_prefix_read_is_literal_and_bounded(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    prefix = "slot_%\\."
    conv = conversation_store.create_conversation()
    other = conversation_store.create_conversation()
    conversation_store.set_labels(other.id, {prefix + "a": "other"})
    conversation_store.set_labels(
        conv.id,
        {
            **{f"other_{index}": "unused" for index in range(600)},
            **{prefix + suffix: suffix for suffix in ("a", "b", "c", "d")},
            **{prefix.upper() + str(index): "case alias" for index in range(3)},
            "slot!x\\.a": "wildcard",
        },
    )
    queries: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(conversation_store._conv_engine, "before_cursor_execute", capture)
    try:
        assert conversation_store.get_labels_with_prefix(conv.id, prefix, limit=3) == {
            prefix + suffix: suffix for suffix in ("a", "b", "c")
        }
    finally:
        event.remove(conversation_store._conv_engine, "before_cursor_execute", capture)
    assert len(queries) == 1, queries
    sql = queries[0][0].translate(str.maketrans("", "", '"`[]'))
    assert all(token in sql for token in ("FROM conversation_labels", "LIKE", "ESCAPE", "LIMIT"))
    assert "FROM conversations" not in sql
    if conversation_store._conv_engine.dialect.name == "sqlite":
        with conversation_store._conv_engine.connect() as connection:
            plan = connection.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + queries[0][0], queries[0][1]
            ).all()
        assert "sqlite_autoindex_conversation_labels_1" in str(plan), plan


# ── Sub-agent child lookup by label ────────────────────


_WINDOW = "omnigent.stores.conversation_store.sqlalchemy_store._CHILD_LABEL_WINDOW"


def _label_lookup_parent(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, dict[str, str]]:
    """A parent whose three newest children are archived, and its child ids by name."""
    # Distinct creation times, so the newest-first order does not rest on a tiebreaker.
    clock = itertools.count(1_000)
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: next(clock)
    )
    parent = store.create_conversation()
    other_parent = store.create_conversation()
    ids: dict[str, str] = {}

    def add_child(name: str, labels: dict[str, str], parent_id: str = parent.id) -> None:
        ids[name] = store.create_conversation(
            kind="sub_agent", title=name, parent_conversation_id=parent_id, labels=labels
        ).id

    for i in range(4):
        add_child(f"agent-{i}", {"native.id": f"agent-{i}", "native.call": f"call-{i}"})
    add_child("older", {"native.id": "shared"})
    add_child("newer", {"native.id": "shared"})
    # Each exact match is older than a value that differs only by case or a trailing space.
    add_child("exact-case", {"native.id": "AbC"})
    add_child("other-case", {"native.id": "abc"})
    add_child("exact-space", {"native.id": "trail"})
    add_child("other-space", {"native.id": "trail "})
    add_child("other-key-case", {"NATIVE.ID": "keyed"})
    add_child("other-key-space", {"native.id ": "keyed"})
    add_child("elsewhere", {"native.id": "shared", "native.call": "call-3"}, other_parent.id)
    for name, value in (("archived-0", "shared"), ("archived-1", "only"), ("archived-2", "x")):
        add_child(name, {"native.id": value})
        store.update_conversation(ids[name], archived=True)
    return parent.id, ids


def _every_match(
    find_page: Callable[..., PagedList[Conversation]],
    parent_id: str,
    label_values: dict[str, list[str]],
) -> list[Conversation]:
    matches: list[Conversation] = []
    after = None
    while True:
        page = find_page(parent_id, label_values, after=after)
        matches += page.data
        if not page.has_more or page.last_id is None:
            return matches
        after = page.last_id


@pytest.mark.parametrize(
    ("label_values", "expected"),
    [
        ({"native.id": ["shared"]}, ["newer", "older"]),
        (
            {"native.id": ["agent-1", "agent-3"], "native.call": ["call-0", "call-1"]},
            ["agent-3", "agent-1", "agent-0"],
        ),
        ({"native.id": ["AbC"]}, ["exact-case"]),
        ({"native.id": ["trail"]}, ["exact-space"]),
        ({"native.id": ["keyed"]}, []),
    ],
    ids=[
        "duplicates",
        "two-keys",
        "case",
        "trailing-space",
        "key-case-and-space",
    ],
)
@pytest.mark.parametrize("include_archived", [False, True])
def test_sub_agent_label_pages_match_the_child_listing(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    label_values: dict[str, list[str]],
    expected: list[str],
    include_archived: bool,
) -> None:
    """Paged to the end, the window read returns what listing every child does."""
    parent_id, ids = _label_lookup_parent(conversation_store, monkeypatch)
    # Three children a window: the first is all archived, and every match lies beyond it.
    monkeypatch.setattr(_WINDOW, 3)

    listed = _every_match(
        functools.partial(
            ConversationStore.find_sub_agent_children_by_label_page,
            conversation_store,
            include_archived=include_archived,
        ),
        parent_id,
        label_values,
    )
    direct = _every_match(
        functools.partial(
            conversation_store.find_sub_agent_children_by_label_page,
            include_archived=include_archived,
        ),
        parent_id,
        label_values,
    )

    if include_archived and label_values == {"native.id": ["shared"]}:
        expected = ["archived-0", *expected]
    assert direct == listed
    assert [child.id for child in direct] == [ids[name] for name in expected]


def test_sub_agent_label_page_examines_one_window_whatever_it_matches(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A window of archived children is one statement: no match, and a cursor past it."""
    if conversation_store._conv_engine.dialect.name == "sqlite":
        pytest.skip("SQLite keeps the listing-based default, which has no windows")
    parent_id, ids = _label_lookup_parent(conversation_store, monkeypatch)
    monkeypatch.setattr(_WINDOW, 3)

    with recorded_statements(db_uri) as statements:
        first = conversation_store.find_sub_agent_children_by_label_page(
            parent_id, {"native.id": ["shared"]}
        )
    second = conversation_store.find_sub_agent_children_by_label_page(
        parent_id, {"native.id": ["shared"]}, after=first.last_id
    )

    assert (first.data, first.last_id, first.has_more) == ([], ids["archived-0"], True)
    assert len([s for s in statements if s.startswith("SELECT")]) == 1
    # The second window holds other-key-space, other-key-case and other-space: no match either.
    assert (second.data, second.last_id, second.has_more) == ([], ids["other-space"], True)


def test_sub_agent_label_page_reads_nothing_for_empty_input(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """No accepted values, or no keys, is an empty page without a query."""
    with recorded_statements(db_uri) as statements:
        pages = [
            conversation_store.find_sub_agent_children_by_label_page("0" * 32, label_values)
            for label_values in ({}, {"native.id": []})
        ]

    assert pages == [PagedList(), PagedList()]
    assert not [s for s in statements if s.startswith("SELECT")]


def test_sub_agent_label_page_keeps_a_subclass_on_its_own_listing(db_uri: str) -> None:
    """A subclass whose listing hides rows keeps hiding them until its own class body opts in."""

    class HidesChildren(SqlAlchemyConversationStore):
        def list_conversations(self, *args: Any, **kwargs: Any) -> PagedList[Conversation]:
            page = super().list_conversations(*args, **kwargs)
            page.data = [child for child in page.data if child.title != "hidden"]
            return page

    class OptsIn(HidesChildren):
        _CHILD_LABEL_WINDOW_READ = True

    class InheritsTheOptIn(OptsIn):
        pass

    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    for title in ("hidden", "shown"):
        store.create_conversation(
            kind="sub_agent", title=title, parent_conversation_id=parent.id, labels={"id": "a"}
        )

    titles = {
        cls: sorted(
            child.title or ""
            for child in cls(db_uri)
            .find_sub_agent_children_by_label_page(parent.id, {"id": ["a"]})
            .data
        )
        for cls in (HidesChildren, OptsIn, InheritsTheOptIn)
    }

    # SQLite keeps the listing-based default whatever the class says.
    windowed = store._conv_engine.dialect.name != "sqlite"
    assert titles == {
        HidesChildren: ["shown"],
        OptsIn: ["hidden", "shown"] if windowed else ["shown"],
        InheritsTheOptIn: ["shown"],
    }


def test_sub_agent_label_pages_keep_listing_order_through_equal_creation_times(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Children created in one second keep the listing's order across windows."""
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: 1_000
    )
    parent = conversation_store.create_conversation()
    # The first and last children inserted share a label, and lie in different windows.
    for i in range(20):
        conversation_store.create_conversation(
            kind="sub_agent",
            title=f"c{i}",
            parent_conversation_id=parent.id,
            labels={"all": "x"} | ({"native.id": "shared"} if i in (0, 19) else {}),
        )
    monkeypatch.setattr(_WINDOW, 3)
    # A window of three matches is hydrated in two batches.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store._CHILD_LABEL_HYDRATE_BATCH_SIZE", 2
    )

    for label_values, count in (({"all": ["x"]}, 20), ({"native.id": ["shared"]}, 2)):
        listed = _every_match(
            functools.partial(
                ConversationStore.find_sub_agent_children_by_label_page, conversation_store
            ),
            parent.id,
            label_values,
        )
        direct = _every_match(
            conversation_store.find_sub_agent_children_by_label_page, parent.id, label_values
        )

        assert len(listed) == count
        assert [child.id for child in direct] == [child.id for child in listed]


@pytest.mark.parametrize("include_archived", [False, True])
def test_sub_agent_label_window_bounds_archived_matches(
    conversation_store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    include_archived: bool,
) -> None:
    """Including archived matches changes the probe, not the window's read bound."""
    parent_id, ids = _label_lookup_parent(conversation_store, monkeypatch)
    monkeypatch.setattr(_WINDOW, 3)

    with recorded_statements(db_uri) as statements:
        matched, last_id, has_more = conversation_store._sub_agent_child_label_window(
            parent_id, {"native.id": ["shared"]}, None, include_archived=include_archived
        )

    assert matched == ([ids["archived-0"]] if include_archived else [])
    assert (last_id, has_more) == (ids["archived-0"], True)
    assert len([statement for statement in statements if statement.startswith("SELECT")]) == 1
