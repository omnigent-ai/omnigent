"""Tests for :class:`SessionJournalStore` against a migrated database."""

from __future__ import annotations

import asyncio
import random
import string
import threading
from collections.abc import Sequence

import pytest
import sqlalchemy as sa

from omnigent.db import current_query_name
from omnigent.db.compression import EncryptedTextPayload, decode, encode_encrypted
from omnigent.db.db_models import MAX_STORED_VALUE_BYTES, SqlSessionJournalEntry
from omnigent.db.utils import get_or_create_engine, shared_read_scope
from omnigent.entities import MessageData, NewConversationItem
from omnigent.entities.session_journal import (
    InvalidJournalEntryError,
    JournalFullError,
    StepNotReadyError,
)
from omnigent.errors import StaleCursorError
from omnigent.server.journal_markers import (
    record_journal_checkpoint,
    record_plan_marker,
    record_status_marker,
)
from omnigent.stores import session_journal_store
from omnigent.stores.conversation_store import ConversationAlreadyExistsError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_journal_store import (
    JOURNAL_DELETE_BATCH,
    JournalEntryTooLargeError,
    JournalSessionNotFoundError,
    SessionJournalStore,
    copy_journal_for_fork,
    reserve_fork_journal,
)

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
OTHER = "5d29bee4350489d66feafecfebd94a97"
MISSING = "f" * 32
RUN = "0b6c5f0d8a7e4c3b9a1d2e3f4a5b6c7d"


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    conversations = SqlAlchemyConversationStore(db_uri)
    for session in (SESSION, OTHER):
        conversations.create_conversation(conversation_id=session)
    return conversations


@pytest.fixture()
def journal(db_uri: str, conversations: SqlAlchemyConversationStore) -> SessionJournalStore:
    del conversations
    return SessionJournalStore(db_uri)


def _plan(*steps: str) -> dict[str, object]:
    return {"name": "The plan", "steps": [{"id": step, "name": step.title()} for step in steps]}


def _note(
    journal: SessionJournalStore, key: str, *, session: str = SESSION, step: str | None = None
):
    return journal.append(session, "note", {"body": f"note {key}"}, idempotency_key=key, step=step)


def _count(db_uri: str, table: str, session: str) -> int:
    with sa.create_engine(db_uri).connect() as conn:
        return conn.execute(
            sa.text(f"SELECT COUNT(*) FROM {table} WHERE conversation_id = :id"),
            {"id": bytes.fromhex(session)},
        ).scalar_one()


def test_appends_take_consecutive_positions_and_plans_count_versions(
    journal: SessionJournalStore,
) -> None:
    first = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "goal"),
        idempotency_key="tool:1",
        scheduled_task_run_id=RUN,
    )
    status = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "p95 430 ms"},
        idempotency_key="tool:2",
        step="baseline",
        scheduled_task_run_id=RUN,
    )
    second = journal.append(
        SESSION,
        "plan",
        _plan("baseline", "opt", "goal"),
        idempotency_key="tool:3",
        scheduled_task_run_id=RUN,
    )

    assert [first.entry.position, status.entry.position, second.entry.position] == [1, 2, 3]
    assert first.entry.content["version"] == 1 and second.entry.content["version"] == 2
    assert first.entry.step is None and first.entry.content["source"] == "agent"
    assert status.entry.content == {
        "status": "done",
        "text": "p95 430 ms",
        "graph_revision": first.entry.content["graph_revision"],
    }
    assert status.entry.scheduled_task_run_id == RUN
    assert all(result.created for result in (first, status, second))
    assert len(status.entry.id) == 32 and status.entry.created_at > 0
    # Another session's journal counts from zero.
    assert _note(journal, "tool:1", session=OTHER).entry.position == 0
    current = journal.current_plan(SESSION)
    assert current is not None and current.id == second.entry.id
    assert current.content["version"] == 2
    assert first.entry.content["graph_revision"] != second.entry.content["graph_revision"]
    for index, starts_run in enumerate([False, False, True]):
        saved = journal.append(
            SESSION,
            "plan",
            {**_plan("goal", "opt", "baseline"), "name": "Saved workflow"},
            idempotency_key=f"save:{index}",
            workflow_id="a" * 32,
            scheduled_task_run_id=RUN,
            start_run=starts_run,
        ).entry
        assert (
            saved.content["graph_revision"] != second.entry.content["graph_revision"]
        ) == starts_run


def test_a_retried_append_returns_the_first_attempts_entry(journal: SessionJournalStore) -> None:
    first = _note(journal, "tool:call_1")
    retry = _note(journal, "tool:call_1")
    assert retry.created is False
    assert retry.entry == first.entry
    assert _note(journal, "tool:call_2").entry.position == 1
    with pytest.raises(InvalidJournalEntryError, match="different kind of entry"):
        journal.append(SESSION, "plan", _plan("a"), idempotency_key="tool:call_1")


def test_a_status_without_a_step_names_the_only_step_of_the_plan(
    journal: SessionJournalStore,
) -> None:
    started = {"status": "started"}
    with pytest.raises(InvalidJournalEntryError, match="the session has no plan"):
        journal.append(SESSION, "status", started, idempotency_key="tool:1")
    journal.append(SESSION, "plan", _plan("nightly"), idempotency_key="tool:2")
    status = journal.append(SESSION, "status", started, idempotency_key="tool:3")
    assert status.entry.step == "nightly"
    journal.append(SESSION, "plan", _plan("nightly", "ship"), idempotency_key="tool:4")
    with pytest.raises(InvalidJournalEntryError, match="exactly one step"):
        journal.append(SESSION, "status", started, idempotency_key="tool:5")
    with pytest.raises(InvalidJournalEntryError, match="a plan names no step"):
        journal.append(SESSION, "plan", _plan("a"), idempotency_key="tool:6", step="a")


@pytest.mark.parametrize("saved_workflow", [False, True])
def test_a_step_takes_a_status_only_after_its_dependencies_are_done(
    journal: SessionJournalStore,
    conversations: SqlAlchemyConversationStore,
    saved_workflow: bool,
) -> None:
    steps = [
        {"id": "deploy", "name": "Deploy"},
        {"id": "verify", "name": "Verify routing", "depends_on": ["deploy"]},
        {"id": "video", "name": "Record the video", "depends_on": ["verify"]},
    ]
    plan = {"name": "Demo", "steps": steps}
    journal.append(
        SESSION,
        "plan",
        plan,
        idempotency_key="k0",
        workflow_id=WORKFLOW if saved_workflow else None,
    )

    def status(key: str, step: str, value: str, text: str | None = "x") -> None:
        content = {"status": value, **({"text": text} if value != "started" else {})}
        journal.append(SESSION, "status", content, idempotency_key=key, step=step)

    with pytest.raises(StepNotReadyError, match="verify waits on deploy") as raised:
        status("k1", "verify", "started")
    assert raised.value.waiting == ["deploy"]
    # Waiting for the user and failed need them done too.
    with pytest.raises(StepNotReadyError, match="video waits on verify"):
        status("k1b", "video", "needs_input", "Which region should the video show?")
    with pytest.raises(StepNotReadyError, match="video waits on verify"):
        status("k2", "video", "failed", "The swap never came up")
    status("k3", "deploy", "started")
    status("k4", "deploy", "failed", "Build broke")
    with pytest.raises(StepNotReadyError):
        status("k5", "verify", "started")
    status("k6", "deploy", "done", "Pod 1/1")
    status("k7", "verify", "done", "Routed")
    status("k7b", "video", "needs_input", "Which region should the video show?")
    status("k8", "video", "started")
    # A step outside the current plan waits on nothing here.
    status("k9", "extra", "started")
    # A retry of a write that went through returns it, whatever changed since.
    status("k8", "video", "started")
    assert [entry.step for entry in journal.list_entries(SESSION).entries][-1] == "extra"

    # Replanning keeps completed dependencies from this run.
    journal.append(SESSION, "plan", plan, idempotency_key="replan")
    status("after-replan", "video", "started")
    journal.append(SESSION, "plan", plan, idempotency_key="next-run", workflow_id=WORKFLOW)
    for replanned in (False, True):
        if replanned:
            journal.append(SESSION, "plan", plan, idempotency_key="next-run-replan")
        for value in ("started", "done", "needs_input", "failed"):
            with pytest.raises(StepNotReadyError, match="verify waits on deploy"):
                status(f"next-run-{replanned}-{value}", "verify", value)
    fork = conversations.fork_conversation(SESSION)
    nested = conversations.fork_conversation(fork.id)
    for session_id in (fork.id, nested.id):
        with pytest.raises(StepNotReadyError, match="verify waits on deploy"):
            journal.append(
                session_id,
                "status",
                {"status": "started"},
                idempotency_key="verify",
                step="verify",
            )
        journal.append(
            session_id,
            "status",
            {"status": "done", "text": "Deployed in fork"},
            idempotency_key="deploy",
            step="deploy",
        )
        journal.append(
            session_id, "status", {"status": "started"}, idempotency_key="verify", step="verify"
        )
        assert all(entry.workflow_id is None for entry in journal.list_entries(session_id).entries)
    assert {plan.conversation_id for plan in journal.list_workflow_runs(WORKFLOW).plans} == {
        SESSION
    }
    status("next-run-deployed", "deploy", "done")
    status("next-run-verify", "verify", "started")


def test_an_append_to_a_missing_session_writes_nothing(
    db_uri: str, journal: SessionJournalStore
) -> None:
    with pytest.raises(JournalSessionNotFoundError):
        _note(journal, "tool:1", session=MISSING)
    assert _count(db_uri, "session_journal_heads", MISSING) == 0
    assert _count(db_uri, "session_journal_entries", MISSING) == 0


def test_the_stored_content_limit_counts_compressed_bytes(
    journal: SessionJournalStore,
) -> None:
    # Random text barely compresses: within the raw limit, but not the stored one.
    noise = random.Random(7)
    goal = lambda: "".join(noise.choices(string.ascii_letters + string.digits, k=300))  # noqa: E731
    steps = [{"id": f"s{index}", "name": f"Step {index}", "goal": goal()} for index in range(90)]
    with pytest.raises(JournalEntryTooLargeError) as raised:
        journal.append(
            SESSION, "plan", {"name": "The plan", "steps": steps}, idempotency_key="tool:1"
        )
    assert raised.value.limit == MAX_STORED_VALUE_BYTES == 16 * 1024 - 1
    assert raised.value.size > MAX_STORED_VALUE_BYTES
    assert journal.list_entries(SESSION).entries == []


def test_pages_follow_cursors_in_both_directions_and_filter(
    journal: SessionJournalStore, request: pytest.FixtureRequest
) -> None:
    journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="k0")
    for index in range(1, 7):
        _note(journal, f"k{index}", step="a" if index % 2 else "b")
    journal.append(
        SESSION, "status", {"status": "done", "text": "ok"}, idempotency_key="k7", step="a"
    )
    loaded_entries: list[SqlSessionJournalEntry] = []

    def record_loaded_entry(entry: SqlSessionJournalEntry, _context: object) -> None:
        loaded_entries.append(entry)

    sa.event.listen(SqlSessionJournalEntry, "load", record_loaded_entry)
    request.addfinalizer(
        lambda: sa.event.remove(SqlSessionJournalEntry, "load", record_loaded_entry)
    )
    everything = journal.list_entries(SESSION, limit=100).entries
    assert [entry.position for entry in everything] == list(range(8))
    ids = [entry.id for entry in everything]

    newest = journal.list_entries(SESSION, limit=3, order="desc")
    assert [entry.position for entry in newest.entries] == [7, 6, 5] and newest.has_more
    older = journal.list_entries(SESSION, limit=3, order="desc", after=newest.entries[-1].id)
    assert [entry.position for entry in older.entries] == [4, 3, 2]
    caught_up = journal.list_entries(SESSION, order="asc", after=ids[5])
    assert [entry.position for entry in caught_up.entries] == [6, 7] and not caught_up.has_more
    window = journal.list_entries(SESSION, order="asc", after=ids[1], before=ids[5])
    assert [entry.position for entry in window.entries] == [2, 3, 4]
    reverse_window = journal.list_entries(SESSION, order="desc", after=ids[5], before=ids[1])
    assert [entry.position for entry in reverse_window.entries] == [4, 3, 2]

    step_a = journal.list_entries(SESSION, step="a")
    assert [entry.position for entry in step_a.entries] == [1, 3, 5, 7]
    notes_a = journal.list_entries(SESSION, kind="note", step="a", order="desc", limit=2)
    assert [entry.position for entry in notes_a.entries] == [5, 3] and notes_a.has_more
    plans = journal.list_entries(SESSION, kind="plan", order="desc", limit=1)
    assert [entry.content["version"] for entry in plans.entries] == [1] and not plans.has_more
    assert loaded_entries == []


def test_page_arguments_are_checked(journal: SessionJournalStore) -> None:
    _note(journal, "k1")
    with pytest.raises(StaleCursorError):
        journal.list_entries(SESSION, after="a" * 32)
    with pytest.raises(ValueError, match="before must be an entry ID"):
        journal.list_entries(SESSION, before="not-an-id")
    with pytest.raises(ValueError, match="limit must be between 1 and 1000"):
        journal.list_entries(SESSION, limit=1001)
    with pytest.raises(ValueError, match="order must be"):
        journal.list_entries(SESSION, order="newest")
    with pytest.raises(ValueError, match="kind must be one of"):
        journal.list_entries(SESSION, kind="objective")
    # A cursor from another session's journal doesn't resolve here.
    other = _note(journal, "k1", session=OTHER).entry.id
    with pytest.raises(StaleCursorError):
        journal.list_entries(SESSION, after=other)


def test_concurrent_appends_get_unique_positions_without_gaps(
    journal: SessionJournalStore,
) -> None:
    errors: list[BaseException] = []

    def append_many(worker: int) -> None:
        try:
            for index in range(10):
                _note(journal, f"tool:{worker}-{index}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=append_many, args=(worker,)) for worker in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    positions = [entry.position for entry in journal.list_entries(SESSION, limit=1000).entries]
    assert positions == list(range(60))


@pytest.mark.parametrize("hooked", [False, True])
def test_deleting_a_session_deletes_its_journal_in_batches(
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
    hooked: bool,
) -> None:
    for index in range(JOURNAL_DELETE_BATCH + 7):
        _note(journal, f"k{index}")
    _note(journal, "k0", session=OTHER)

    # Commit boundaries expose lock growth that bounded DELETE statements alone conceal.
    if hooked:
        conversations.on_delete(lambda _deleted: None)
    committed = []
    pending = {}

    def record_delete(connection, cursor, statement, *_args):
        if statement.startswith("DELETE FROM session_journal_entries"):
            pending[connection] = pending.get(connection, 0) + cursor.rowcount

    def record_commit(connection):
        removed = pending.pop(connection, 0)
        if removed:
            committed.append(removed)

    sa.event.listen(conversations._engine, "after_cursor_execute", record_delete)
    sa.event.listen(conversations._engine, "commit", record_commit)
    try:
        assert asyncio.run(conversations.delete_conversation(SESSION)) is True
    finally:
        sa.event.remove(conversations._engine, "after_cursor_execute", record_delete)
        sa.event.remove(conversations._engine, "commit", record_commit)
    assert committed == [JOURNAL_DELETE_BATCH, 7]
    assert _count(db_uri, "session_journal_entries", SESSION) == 0
    assert _count(db_uri, "session_journal_heads", SESSION) == 0
    assert [entry.position for entry in journal.list_entries(OTHER).entries] == [0]
    with pytest.raises(JournalSessionNotFoundError):
        _note(journal, "late")
    assert _count(db_uri, "session_journal_heads", SESSION) == 0


def test_journal_deletion_removes_ranges_across_sessions_in_key_order(
    db_uri: str, journal: SessionJournalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_journal_store, "JOURNAL_DELETE_BATCH", 3)
    for index in range(4):
        _note(journal, f"a{index}")
        _note(journal, f"b{index}", session=OTHER)
    engine = sa.create_engine(db_uri)
    per_session = 4

    def check_scan(_connection, cursor, statement, parameters, _context, _executemany):
        if not statement.startswith("SELECT") or "FROM session_journal_entries" not in statement:
            return
        cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters)
        nodes = [cursor.fetchone()[0][0]["Plan"]]
        while nodes:
            node = nodes.pop()
            assert node.get("Rows Removed by Filter", 0) <= 3, node
            nodes.extend(node.get("Plans", []))

    if engine.dialect.name == "postgresql":
        # Late target IDs expose a PK scan that filters out unrelated conversations.
        per_session = 100
        with engine.begin() as connection:
            template = dict(
                connection.execute(sa.select(SqlSessionJournalEntry.__table__).limit(1))
                .mappings()
                .one()
            )
            keys = [
                (f"{index + 1:032x}", position)
                for index in range(98)
                for position in range(per_session)
            ] + [
                (session_id, position)
                for session_id in (SESSION, OTHER)
                for position in range(4, per_session)
            ]
            connection.execute(
                sa.insert(SqlSessionJournalEntry),
                [
                    {
                        **template,
                        "conversation_id": session_id,
                        "position": position,
                        "id": f"{index + 1:032x}",
                        "idempotency_key": f"scan:{position}",
                    }
                    for index, (session_id, position) in enumerate(keys)
                ],
            )
            connection.exec_driver_sql("ANALYZE session_journal_entries")
        sa.event.listen(engine, "before_cursor_execute", check_scan)
    try:
        with sa.orm.Session(engine) as session:
            removed = [
                session_journal_store.delete_journal_entries_batch(session, [OTHER, SESSION])
                for _ in range((2 * per_session + 2) // 3 + 1)
            ]
            session.commit()
    finally:
        if engine.dialect.name == "postgresql":
            sa.event.remove(engine, "before_cursor_execute", check_scan)
        engine.dispose()
    assert removed == [3] * (2 * per_session // 3) + [2 * per_session % 3, 0]
    assert _count(db_uri, "session_journal_entries", SESSION) == 0
    assert _count(db_uri, "session_journal_entries", OTHER) == 0
    if per_session == 100:
        assert _count(db_uri, "session_journal_entries", f"{1:032x}") == per_session


@pytest.mark.parametrize("failure", [None, "copy", "publish"])
def test_a_fork_carries_the_journal_and_continues_it(
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
    db_uri: str,
) -> None:
    monkeypatch.setattr("omnigent.stores.session_journal_store.JOURNAL_COPY_BATCH", 2)
    journal.append(
        SESSION,
        "plan",
        _plan("deploy", "video"),
        idempotency_key="k0",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Pod 1/1"},
        idempotency_key="k1",
        step="deploy",
        scheduled_task_run_id=RUN,
    )
    journal.append(
        SESSION,
        "note",
        {"body": "Swap is up"},
        idempotency_key="k2",
        step="video",
        scheduled_task_run_id=RUN,
    )
    source = journal.list_entries(SESSION).entries

    reads = 0

    def inspect_batch(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal reads
        if (current_query_name() or "").endswith(
            "copy_fork_journal_batch"
        ) and statement.startswith("SELECT"):
            reads += 1
            assert "LIMIT" in statement
            if reads == 2 and failure == "copy":
                raise RuntimeError("copy interrupted")
        if (
            failure == "publish"
            and (current_query_name() or "").endswith("insert_fork_conversation")
            and statement.startswith("INSERT")
        ):
            raise RuntimeError("publish interrupted")

    sa.event.listen(conversations._engine, "before_cursor_execute", inspect_batch)
    try:
        if failure:
            with pytest.raises(RuntimeError, match=f"{failure} interrupted"):
                conversations.fork_conversation(SESSION)
            assert {c.id for c in conversations.list_conversations().data} == {SESSION, OTHER}
            with sa.create_engine(db_uri).connect() as connection:
                assert (
                    connection.execute(
                        sa.text("SELECT COUNT(*) FROM session_journal_entries")
                    ).scalar_one()
                    == 4
                )
                assert (
                    connection.execute(
                        sa.text("SELECT COUNT(*) FROM session_journal_heads")
                    ).scalar_one()
                    == 1
                )
            return
        fork = conversations.fork_conversation(SESSION)
    finally:
        sa.event.remove(conversations._engine, "before_cursor_execute", inspect_batch)
    assert reads == 2
    copied = journal.list_entries(fork.id).entries
    assert [(e.position, e.kind, e.step, e.content) for e in copied] == [
        (e.position, e.kind, e.step, e.content) for e in source
    ]
    assert [e.created_at for e in copied] == [e.created_at for e in source]
    assert not {e.id for e in copied} & {e.id for e in source}
    # A run's history lists each entry once, under the session that served it.
    assert [e.scheduled_task_run_id for e in copied] == [None, None, None, None]
    assert journal.current_plan(fork.id).content == journal.current_plan(SESSION).content
    # Retrying a caller-supplied target must preserve its published journal,
    # including when the new source has no journal to stage.
    for source_id in (SESSION, OTHER):
        with pytest.raises(ConversationAlreadyExistsError):
            conversations._fork_conversation_with_id(fork.id, source_id)
        assert journal.list_entries(fork.id).entries == copied
    # The fork goes on from where its copy ends; the parent is untouched.
    started = journal.append(
        fork.id, "status", {"status": "started"}, idempotency_key="k3", step="video"
    )
    assert started.entry.position == 4
    assert (
        started.entry.content["graph_revision"]
        == journal.current_plan(fork.id).content["graph_revision"]
    )
    assert len(journal.list_entries(SESSION).entries) == 4


@pytest.mark.parametrize("copy_journal", [False, True])
@pytest.mark.parametrize("state", ["reserved", "staged", "orphaned"])
def test_a_competing_fork_leaves_another_attempts_staged_journal(
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
    db_uri: str,
    copy_journal: bool,
    state: str,
) -> None:
    _note(journal, "source")
    reserve_fork_journal(conversations._session_immediate, MISSING)
    if state != "reserved":
        assert copy_journal_for_fork(conversations._session_immediate, SESSION, MISSING) == 1
    if state == "orphaned":
        with sa.create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.text("DELETE FROM session_journal_heads WHERE conversation_id = :id"),
                {"id": bytes.fromhex(MISSING)},
            )

    with pytest.raises(sa.exc.IntegrityError if state == "reserved" else ValueError):
        conversations._fork_conversation_with_id(MISSING, SESSION, copy_journal=copy_journal)
    assert _count(db_uri, "session_journal_entries", MISSING) == int(state != "reserved")
    assert _count(db_uri, "session_journal_heads", MISSING) == int(state != "orphaned")
    assert {c.id for c in conversations.list_conversations().data} == {SESSION, OTHER}


def test_a_side_chat_or_an_empty_fork_starts_with_no_journal(
    conversations: SqlAlchemyConversationStore, journal: SessionJournalStore
) -> None:
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0")
    side_chat = conversations.fork_conversation(SESSION, side_chat_parent_id=SESSION)
    empty = conversations.fork_conversation(SESSION, copy_items=False)
    for fork in (side_chat, empty):
        assert journal.list_entries(fork.id).entries == []
        assert journal.current_plan(fork.id) is None


def test_a_fork_that_leaves_the_journal_keeps_its_history_and_starts_one(
    conversations: SqlAlchemyConversationStore, journal: SessionJournalStore
) -> None:
    # An automation run's copy of its source session plans its own work.
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0")
    fork = conversations.fork_conversation(SESSION, copy_journal=False)
    assert journal.list_entries(fork.id).entries == []
    first = journal.append(fork.id, "plan", _plan("b"), idempotency_key="k1")
    assert first.entry.position == 0
    assert [e.kind for e in journal.list_entries(SESSION).entries] == ["plan"]


@pytest.mark.asyncio
async def test_a_truncated_fork_copies_only_what_its_history_wrote(
    monkeypatch: pytest.MonkeyPatch,
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
) -> None:
    monkeypatch.setattr("omnigent.stores.session_journal_store.now_epoch", lambda: 100)
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: 100
    )

    def reply(response_id: str) -> None:
        conversations.append(
            SESSION,
            [
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role="assistant",
                        agent="agent",
                        content=[{"type": "text", "text": "Ready"}],
                    ),
                )
            ],
        )

    reply("before-plan")
    first = journal.append(SESSION, "plan", _plan("a"), idempotency_key="plan").entry
    await record_plan_marker(conversations, SESSION, first, None)
    note = _note(journal, "note").entry
    await record_journal_checkpoint(conversations, SESSION, note)
    reply("copied")
    later = journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="later").entry
    await record_plan_marker(conversations, SESSION, later, first)
    done = journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "After the cutoff"},
        idempotency_key="done",
        step="a",
    ).entry
    await record_status_marker(conversations, SESSION, done, later)
    reply("left-behind")

    empty = conversations.fork_conversation(SESSION, up_to_response_id="before-plan")
    assert journal.list_entries(empty.id).entries == []
    fork = conversations.fork_conversation(SESSION, up_to_response_id="copied")
    nested = conversations.fork_conversation(fork.id, up_to_response_id="copied")
    for session_id in (fork.id, nested.id):
        copied = journal.list_entries(session_id).entries
        assert [(entry.kind, entry.content) for entry in copied] == [
            (first.kind, first.content),
            (note.kind, note.content),
        ]
        assert {entry.created_at for entry in copied} == {100}
        markers = [
            item.data.resource["entry_id"]
            for item in conversations.list_items(session_id).data
            if item.type == "resource_event"
        ]
        assert markers == [entry.id for entry in copied]
    assert len(journal.list_entries(SESSION).entries) == 4
    full = conversations.fork_conversation(SESSION)
    assert journal.current_plan(full.id).content == later.content
    assert journal.plan_step_statuses([journal.current_plan(full.id)])[0]["a"].content == (
        done.content
    )


WORKFLOW = "9a3c1e5b7d2f4a6c8e0b1d3f5a7c9e2b"
OTHER_WORKFLOW = "1f2e3d4c5b6a79881726354453627180"


def test_a_plan_names_its_workflow_and_the_entries_under_it_carry_it(
    journal: SessionJournalStore,
) -> None:
    run = journal.append(
        SESSION, "plan", _plan("tests"), idempotency_key="k0", workflow_id=WORKFLOW.upper()
    )
    status = journal.append(
        SESSION, "status", {"status": "started"}, idempotency_key="k1", step="tests"
    )
    note = _note(journal, "k2")
    replan = journal.append(SESSION, "plan", _plan("tests", "docs"), idempotency_key="k3")
    after = _note(journal, "k4")

    assert run.entry.workflow_id == WORKFLOW
    assert [status.entry.workflow_id, note.entry.workflow_id] == [WORKFLOW, WORKFLOW]
    # A replan names no workflow, so what follows it carries none.
    assert [replan.entry.workflow_id, after.entry.workflow_id] == [None, None]
    assert [e.workflow_id for e in journal.list_entries(SESSION).entries] == [
        WORKFLOW,
        WORKFLOW,
        WORKFLOW,
        WORKFLOW,
        None,
        None,
    ]
    with pytest.raises(InvalidJournalEntryError, match="only a plan names a workflow"):
        journal.append(
            SESSION,
            "note",
            {"body": "x"},
            idempotency_key="k5",
            workflow_id=WORKFLOW,
        )
    with pytest.raises(InvalidJournalEntryError, match="workflow_id must be a workflow ID"):
        journal.append(SESSION, "plan", _plan("tests"), idempotency_key="k6", workflow_id="nope")


def test_a_workflows_runs_page_newest_first_across_sessions(
    monkeypatch: pytest.MonkeyPatch,
    conversations: SqlAlchemyConversationStore,
    journal: SessionJournalStore,
) -> None:
    times = iter((100, 200, 300, 400, 500, 500, 600))
    monkeypatch.setattr("omnigent.stores.session_journal_store.now_epoch", lambda: next(times))
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0", workflow_id=WORKFLOW)
    journal.append(OTHER, "plan", _plan("a"), idempotency_key="k1", workflow_id=WORKFLOW)
    journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="k2")  # a replan
    journal.append(OTHER, "plan", _plan("x"), idempotency_key="k3", workflow_id=OTHER_WORKFLOW)
    # The same second: the session ID, then the position, breaks the tie.
    journal.append(SESSION, "plan", _plan("c"), idempotency_key="k4", workflow_id=WORKFLOW)
    journal.append(OTHER, "plan", _plan("c"), idempotency_key="k5", workflow_id=WORKFLOW)
    journal.append(
        SESSION, "status", {"status": "done", "text": "ok"}, idempotency_key="k6", step="c"
    )
    conversations.fork_conversation(SESSION)  # A copy isn't a run.

    first = journal.list_workflow_runs(WORKFLOW, limit=2)
    rest = journal.list_workflow_runs(WORKFLOW, limit=2, before=first.next_cursor)

    assert [(p.conversation_id, p.created_at) for p in first.plans] == [
        (OTHER, 500),
        (SESSION, 500),
    ]
    assert [(p.conversation_id, p.created_at) for p in rest.plans] == [
        (OTHER, 200),
        (SESSION, 100),
    ]
    assert rest.next_cursor is None
    assert [p.content["steps"][0]["id"] for p in rest.plans] == ["a", "a"]
    assert journal.list_workflow_runs(OTHER_WORKFLOW).plans[0].conversation_id == OTHER
    with pytest.raises(ValueError, match="cursor"):
        journal.list_workflow_runs(WORKFLOW, before="100.nope.1")
    with pytest.raises(ValueError, match="workflow_id"):
        journal.list_workflow_runs("nope")

    if journal._dialect == "sqlite":
        engine = session_journal_store.get_or_create_engine(journal.storage_location)
        instructions, connections = [], set()

        def capture(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith("SELECT"):
                raw = connection.connection.driver_connection
                connections.add(raw)
                raw.set_progress_handler(lambda: instructions.append(1) or 0, 1)

        def measured_page():
            instructions.clear()
            sa.event.listen(engine, "before_cursor_execute", capture)
            try:
                page = journal.list_workflow_runs(WORKFLOW, limit=2, before=first.next_cursor)
                assert instructions
                return page, len(instructions)
            finally:
                sa.event.remove(engine, "before_cursor_execute", capture)
                for connection in connections:
                    connection.set_progress_handler(None, 0)

        baseline_page, baseline_cost = measured_page()
        # Many other sessions share the cursor's second but precede it in the index.
        with engine.begin() as connection:
            template = dict(
                connection.execute(
                    sa.select(SqlSessionJournalEntry.__table__).where(
                        SqlSessionJournalEntry.id == first.plans[0].id
                    )
                )
                .mappings()
                .one()
            )
            connection.execute(
                sa.insert(SqlSessionJournalEntry),
                [
                    {**template, "conversation_id": f"{2**127 + index:032x}"}
                    for index in range(2000)
                ],
            )
        deep_page, deep_cost = measured_page()
        assert deep_page == baseline_page
        assert deep_cost <= baseline_cost + 100, (baseline_cost, deep_cost)


@pytest.mark.parametrize("encrypted", [False, True])
def test_legacy_graph_revisions_ignore_saves_and_isolate_replans_and_invocations(
    journal: SessionJournalStore, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    if encrypted:
        journal = _SealedJournal(journal.storage_location)
    monkeypatch.setattr(session_journal_store, "JOURNAL_COPY_BATCH", 2)
    first = journal.append(SESSION, "plan", _plan("a", "b"), idempotency_key="first").entry
    for index in range(3):
        saved = journal.append(
            SESSION,
            "plan",
            {**_plan("b", "a"), "name": f"Renamed {index}"},
            idempotency_key=f"save:{index}",
            workflow_id=WORKFLOW,
            start_run=False,
        ).entry
    changed_content = {
        "name": "Changed dependencies",
        "steps": [
            {"id": "a", "name": "A"},
            {"id": "b", "name": "B", "depends_on": ["a"]},
        ],
    }
    changed = journal.append(SESSION, "plan", changed_content, idempotency_key="changed").entry
    renamed = journal.append(
        SESSION, "plan", {**changed_content, "name": "Renamed"}, idempotency_key="renamed"
    ).entry
    next_run = journal.append(
        SESSION, "plan", changed_content, idempotency_key="next-run", workflow_id=WORKFLOW
    ).entry
    latest = journal.append(SESSION, "plan", changed_content, idempotency_key="latest").entry
    assert journal.plan_graph_revisions([saved, renamed, latest]) == [
        entry.content["graph_revision"] for entry in (first, changed, next_run)
    ]

    # Old journals lack revision IDs, including across later saves and invocations.
    plans = journal.list_entries(SESSION, kind="plan").entries
    with sa.create_engine(journal.storage_location).begin() as connection:
        for plan in plans:
            content = {
                key: value for key, value in plan.content.items() if key != "graph_revision"
            }
            connection.execute(
                sa.update(SqlSessionJournalEntry)
                .where(SqlSessionJournalEntry.id == plan.id)
                .values(content=journal._stored_contents([content])[0])
            )
    legacy = {entry.id: entry for entry in journal.list_entries(SESSION, kind="plan").entries}
    transactions: list[object] = []

    def capture(connection, _cursor, statement, _parameters, _context, _executemany):
        if "session_journal_entries" in statement:
            transaction = connection.get_transaction()
            assert transaction is not None
            transactions.append(transaction)

    engine = get_or_create_engine(journal.storage_location)
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        with shared_read_scope():
            assert journal.plan_graph_revisions(
                [legacy[entry.id] for entry in (saved, renamed, latest, first)]
            ) == [first.position, changed.position, next_run.position, first.position]
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert len(transactions) > 4
    assert len({id(transaction) for transaction in transactions}) == len(transactions)


@pytest.mark.parametrize("next_workflow", [None, WORKFLOW, OTHER_WORKFLOW])
def test_plan_step_statuses_reads_each_steps_newest_status(
    journal: SessionJournalStore, next_workflow: str | None
) -> None:
    plan = journal.append(
        SESSION, "plan", _plan("a", "b", "c"), idempotency_key="k0", workflow_id=WORKFLOW
    ).entry
    for key, step, status in (("k1", "a", "started"), ("k2", "a", "done"), ("k3", "b", "failed")):
        journal.append(
            SESSION, "status", {"status": status, "text": "x"}, idempotency_key=key, step=step
        )
    other = journal.append(OTHER, "plan", _plan("a"), idempotency_key="k4").entry
    assert journal.run_latest_plans([plan, other]) == [plan, other]

    statuses = journal.plan_step_statuses([plan, other])
    assert [{step: e.content["status"] for step, e in s.items()} for s in statuses] == [
        {"a": "done", "b": "failed"},
        {},
    ]
    assert statuses[0]["a"].kind == "status" and statuses[0]["a"].step == "a"

    later = journal.append(
        SESSION,
        "plan",
        _plan("a", "b", "c"),
        idempotency_key="k5",
        workflow_id=next_workflow,
    ).entry
    assert journal.run_latest_plans([plan, other, later]) == [
        later if next_workflow is None else plan,
        other,
        later,
    ]
    assert journal.plan_step_statuses([later]) == (
        [statuses[0]] if next_workflow is None else [{}]
    )
    journal.append(SESSION, "status", {"status": "started"}, idempotency_key="k6", step="a")
    journal.append(
        SESSION, "status", {"status": "done", "text": "Finished c"}, idempotency_key="k7", step="c"
    )

    # Replans keep updating a run; a new invocation isolates reused step IDs.
    original_statuses = (
        {"a": "started", "b": "failed", "c": "done"}
        if next_workflow is None
        else {"a": "done", "b": "failed"}
    )
    assert [
        {step: entry.content["status"] for step, entry in current.items()}
        for current in journal.plan_step_statuses([later, other, plan])
    ] == [
        original_statuses if next_workflow is None else {"a": "started", "c": "done"},
        {},
        original_statuses,
    ]


@pytest.mark.parametrize("batch_size", [None, 2])
@pytest.mark.parametrize("operation", ["current", "next"])
def test_run_boundary_pages_share_one_bounded_read(
    journal: SessionJournalStore,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    batch_size: int | None,
    operation: str,
) -> None:
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from tests._helpers.statements import recorded_statements

    if batch_size is not None:
        monkeypatch.setattr(session_journal_store, "_RUN_BOUNDARY_BATCH_SIZE", batch_size)
    sealed = _SealedJournal(journal.storage_location)
    first = sealed.append(
        SESSION, "plan", _plan("a"), idempotency_key="first", workflow_id=WORKFLOW
    ).entry
    replan = sealed.append(SESSION, "plan", _plan("a"), idempotency_key="replan").entry
    second = sealed.append(
        SESSION, "plan", _plan("a"), idempotency_key="second", workflow_id=WORKFLOW
    ).entry
    third = sealed.append(
        SESSION, "plan", _plan("a"), idempotency_key="third", workflow_id=WORKFLOW
    ).entry
    other = sealed.append(OTHER, "plan", _plan("a"), idempotency_key="other").entry
    legacy_id = "6" * 32
    conversations.create_conversation(conversation_id=legacy_id)
    legacy = sealed.append(legacy_id, "plan", _plan("a"), idempotency_key="legacy").entry
    boundaries = sealed.list_entries(SESSION, kind="plan_status").entries
    engine = get_or_create_engine(sealed.storage_location)
    with engine.begin() as connection:
        for boundary, created_at in zip(boundaries, [500, 300, 100], strict=True):
            connection.execute(
                sa.update(SqlSessionJournalEntry)
                .where(
                    SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                    SqlSessionJournalEntry.conversation_id == SESSION,
                    SqlSessionJournalEntry.position == boundary.position,
                )
                .values(created_at=created_at)
            )
        connection.execute(
            sa.delete(SqlSessionJournalEntry).where(
                SqlSessionJournalEntry.workspace_id == current_workspace_id(),
                SqlSessionJournalEntry.conversation_id == legacy_id,
                SqlSessionJournalEntry.kind == session_journal_store._PLAN_STATUS_KIND,
            )
        )
    plans = [second, other, first, third, replan, legacy, first]
    sealed.calls.clear()

    def check_mysql_hints(connection, _cursor, statement, *_args):
        if engine.dialect.name == "mysql" and statement.startswith("SELECT"):
            warnings = connection.exec_driver_sql("SHOW WARNINGS").mappings().all()
            # A deadline on a non-leading UNION arm is rejected with warning 3125.
            assert all(warning["Code"] != 3125 for warning in warnings), warnings

    sa.event.listen(engine, "after_cursor_execute", check_mysql_hints)
    try:
        with recorded_statements(engines=[engine]) as statements:
            if operation == "current":
                assert sealed.current_run_plan_ids(plans) == {third.id, other.id, legacy.id}
            else:
                assert sealed.next_run_starts(plans) == [100, None, 300, None, 300, None, 300]
    finally:
        sa.event.remove(engine, "after_cursor_execute", check_mysql_hints)
    reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    probes = (
        len({plan.conversation_id for plan in plans}) if operation == "current" else len(plans)
    )
    capacity = sealed._run_boundary_batch_size
    assert len(reads) == (probes + capacity - 1) // capacity
    assert all("content" not in sql.lower() for sql in reads)
    assert sealed.calls == []

    with workspace_scope(current_workspace_id() + 1):
        assert sealed.current_run_plan_ids(plans) == {plan.id for plan in plans}
        assert sealed.next_run_starts(plans) == [None] * len(plans)
    with recorded_statements(engines=[engine]) as statements:
        assert sealed.current_run_plan_ids([]) == set()
        assert sealed.next_run_starts([]) == []
    assert statements == []


def test_run_boundary_batches_fit_d1_parameter_budget(journal: SessionJournalStore) -> None:
    plan = journal.append(SESSION, "plan", _plan("a"), idempotency_key="plan").entry
    journal._dialect = "cloudflare_d1"
    parameter_counts: list[int] = []

    def enforce_parameter_budget(_connection, _cursor, statement, parameters, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            parameter_counts.append(len(parameters))
            assert len(parameters) <= 100

    engine = get_or_create_engine(journal.storage_location)
    sa.event.listen(engine, "before_cursor_execute", enforce_parameter_budget)
    try:
        assert journal.next_run_starts([plan] * 21) == [None] * 21
    finally:
        sa.event.remove(engine, "before_cursor_execute", enforce_parameter_budget)
    assert 1 <= len(parameter_counts) <= 3


@pytest.mark.parametrize("batch_size", [None, 2])
@pytest.mark.parametrize("encrypted", [False, True])
def test_first_workflow_runs_batch_each_sessions_first_plan(
    journal: SessionJournalStore,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    batch_size: int | None,
    encrypted: bool,
) -> None:
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from tests._helpers.statements import recorded_statements

    if batch_size is not None:
        monkeypatch.setattr(session_journal_store, "_RUN_BOUNDARY_BATCH_SIZE", batch_size)
    if encrypted:
        journal = _SealedJournal(journal.storage_location)
    first = journal.append(
        SESSION, "plan", _plan("first"), idempotency_key="first", workflow_id=WORKFLOW
    ).entry
    journal.append(
        SESSION, "plan", _plan("later"), idempotency_key="later", workflow_id=OTHER_WORKFLOW
    )
    journal.append(OTHER, "plan", _plan("unsaved"), idempotency_key="unsaved")
    journal.append(OTHER, "plan", _plan("saved"), idempotency_key="saved", workflow_id=WORKFLOW)
    notes_only, empty, noted = (f"{number:032x}" for number in (6, 7, 8))
    for session_id in (notes_only, empty, noted):
        conversations.create_conversation(conversation_id=session_id)
    _note(journal, "notes-only", session=notes_only)
    _note(journal, "before-plan", session=noted)
    after_note = journal.append(
        noted, "plan", _plan("after-note"), idempotency_key="plan", workflow_id=OTHER_WORKFLOW
    ).entry
    session_ids = [SESSION, OTHER, MISSING, notes_only, empty, noted, SESSION]
    engine = get_or_create_engine(journal.storage_location)
    if encrypted:
        journal.calls.clear()
    with recorded_statements(engines=[engine]) as statements:
        found = journal.first_workflow_runs(session_ids)
    assert found == {SESSION: first, noted: after_note}
    reads = [statement for statement in statements if "FROM session_journal_entries" in statement]
    capacity = journal._run_boundary_batch_size
    assert len(reads) == (len(set(session_ids)) + capacity - 1) // capacity
    if encrypted:
        assert journal.calls == [("decrypt", 2)]

    assert journal.first_workflow_runs([SESSION]) == {SESSION: first}
    assert journal.first_workflow_runs([OTHER]) == {}
    with workspace_scope(current_workspace_id() + 1):
        assert journal.first_workflow_runs(session_ids) == {}
    with recorded_statements(engines=[engine]) as statements:
        assert journal.first_workflow_runs([]) == {}
    assert statements == []


def test_first_workflow_run_batches_fit_d1_parameter_budget(
    journal: SessionJournalStore, conversations: SqlAlchemyConversationStore
) -> None:
    session_ids = [f"{number:032x}" for number in range(20, 41)]
    for session_id in session_ids:
        conversations.create_conversation(conversation_id=session_id)
    first = journal.append(
        session_ids[-1], "plan", _plan("build"), idempotency_key="plan", workflow_id=WORKFLOW
    ).entry
    journal._dialect = "cloudflare_d1"
    parameter_counts: list[int] = []

    def enforce_parameter_budget(_connection, _cursor, statement, parameters, *_args):
        if "FROM session_journal_entries" in statement:
            parameter_counts.append(len(parameters))
            assert len(parameters) <= 100

    engine = get_or_create_engine(journal.storage_location)
    sa.event.listen(engine, "before_cursor_execute", enforce_parameter_budget)
    try:
        assert journal.first_workflow_runs(session_ids) == {session_ids[-1]: first}
    finally:
        sa.event.remove(engine, "before_cursor_execute", enforce_parameter_budget)
    assert len(parameter_counts) == 3


@pytest.mark.parametrize("continuation_kind", ["plan", "status", "note"])
@pytest.mark.parametrize("encrypted", [False, True])
def test_an_automation_runs_start_plan_is_its_first(
    journal: SessionJournalStore, continuation_kind: str, encrypted: bool
) -> None:
    if encrypted:
        journal = _SealedJournal(journal.storage_location)
    other_run = "1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f"
    journal.append(SESSION, "plan", _plan("old"), idempotency_key="k0")
    content = {
        "name": "The plan",
        "steps": [
            {"id": "a", "name": "First"},
            {"id": "b", "name": "Second", "depends_on": ["a"]},
        ],
    }
    first = journal.append(
        SESSION, "plan", content, idempotency_key="k1", scheduled_task_run_id=RUN
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Finished a"},
        idempotency_key="a-done",
        step="a",
        scheduled_task_run_id=RUN,
    )
    replan = journal.append(
        SESSION, "plan", content, idempotency_key="k2", scheduled_task_run_id=RUN
    ).entry
    journal.append(
        SESSION,
        "status",
        {"status": "done", "text": "Finished b"},
        idempotency_key="b-done",
        step="b",
        scheduled_task_run_id=RUN,
    )
    journal.append(OTHER, "note", {"body": "x"}, idempotency_key="k3", scheduled_task_run_id=RUN)

    plans = journal.run_start_plans([(RUN, SESSION), (other_run, SESSION), (RUN, OTHER)])
    assert [plan.id if plan else None for plan in plans] == [first.id, None, None]
    assert journal.run_latest_plans([first]) == [replan]
    assert journal.is_current_run(SESSION, first.id, RUN)
    assert not journal.is_current_run(OTHER, first.id, RUN)
    assert not journal.is_current_run(SESSION, MISSING, RUN)
    assert not journal.is_current_run(SESSION, first.id, other_run)
    completed = journal.plan_step_statuses([first])
    assert {step: entry.content["status"] for step, entry in completed[0].items()} == {
        "a": "done",
        "b": "done",
    }
    if continuation_kind != "plan":
        # A continuation may reuse the graph without writing another plan.
        before = journal.list_entries(SESSION).entries
        with pytest.raises(StepNotReadyError, match="b waits on a"):
            journal.append(
                SESSION,
                "status",
                {"status": "started"},
                idempotency_key="blocked",
                step="b",
                scheduled_task_run_id=other_run,
            )
        assert journal.list_entries(SESSION).entries == before
    continuation_content = (
        content
        if continuation_kind == "plan"
        else {"status": "started"}
        if continuation_kind == "status"
        else {"body": "Starting the next occurrence"}
    )
    started = journal.append(
        SESSION,
        continuation_kind,
        continuation_content,
        idempotency_key="k4",
        step="a" if continuation_kind == "status" else None,
        scheduled_task_run_id=other_run,
    ).entry
    second = journal.run_start_plans([(other_run, SESSION)])[0]
    assert second is not None
    assert second.content["steps"] == first.content["steps"]
    assert journal.run_latest_plans([first, second]) == [replan, second]
    assert not journal.is_current_run(SESSION, first.id, RUN)
    assert journal.is_current_run(SESSION, second.id, other_run)
    with pytest.raises(StepNotReadyError, match="b waits on a"):
        journal.append(
            SESSION,
            "status",
            {"status": "started"},
            idempotency_key="next-b",
            step="b",
            scheduled_task_run_id=other_run,
        )
    journal.append(
        SESSION,
        "status",
        {"status": "started"},
        idempotency_key="next-a",
        step="a",
        scheduled_task_run_id=other_run,
    )
    assert journal.plan_step_statuses([first]) == completed
    assert journal.plan_step_statuses([second])[0]["a"].content["status"] == "started"
    # Retrying the start must not insert another boundary or reset dependencies.
    retry = journal.append(
        SESSION,
        continuation_kind,
        continuation_content,
        idempotency_key="k4",
        step="a" if continuation_kind == "status" else None,
        scheduled_task_run_id=other_run,
    )
    assert not retry.created and retry.entry == started
    assert len(journal.list_entries(SESSION, kind="plan_status").entries) == 2


class _SealedJournal(SessionJournalStore):
    """A deployment that encrypts journal content with a key service, one call per batch."""

    def __init__(self, storage_location: str, *, overhead: int = 4) -> None:
        super().__init__(storage_location)
        self.overhead = overhead
        self.calls: list[tuple[str, int]] = []

    def _encode_contents(self, texts: Sequence[str]) -> list[bytes]:
        self.calls.append(("encrypt", len(texts)))
        return [
            encode_encrypted(
                EncryptedTextPayload(text.encode()[::-1], {"key": "k" * self.overhead})
            )
            for text in texts
        ]

    def _decode_contents(self, stored: Sequence[bytes]) -> list[str]:
        self.calls.append(("decrypt", len(stored)))
        return [
            decode(bytes(value), decrypt=lambda payload: payload.ciphertext[::-1].decode()) or ""
            for value in stored
        ]


def test_a_deployment_encrypts_content_a_batch_at_a_time(
    db_uri: str, conversations: SqlAlchemyConversationStore
) -> None:
    del conversations
    sealed = _SealedJournal(db_uri)
    steps = [{"id": "a", "name": "A"}, {"id": "b", "name": "B", "depends_on": ["a"]}]
    sealed.append(SESSION, "plan", {"name": "The plan", "steps": steps}, idempotency_key="k1")
    sealed.append(
        SESSION, "status", {"status": "done", "text": "ok"}, idempotency_key="k2", step="a"
    )
    sealed.calls.clear()
    # Revision metadata comes from the plan before encrypting the new status.
    sealed.append(SESSION, "status", {"status": "started"}, idempotency_key="k3", step="b")
    assert sealed.calls == [("decrypt", 1), ("decrypt", 1), ("encrypt", 1)]

    sealed.calls.clear()
    entries = sealed.list_entries(SESSION).entries
    assert [entry.content.get("status") for entry in entries] == [None, "done", "started"]
    statuses = sealed.plan_step_statuses([entries[0]])
    assert {step: entry.content["status"] for step, entry in statuses[0].items()} == {
        "a": "done",
        "b": "started",
    }
    assert sealed.calls == [("decrypt", 3), ("decrypt", 2)]

    sealed.calls.clear()
    first_page = sealed.list_entries(SESSION, limit=2)
    assert first_page.entries == entries[:2] and first_page.has_more
    assert sealed.calls == [("decrypt", 2)]

    # Stored values say they're encrypted, so a store without the key fails closed.
    with sa.create_engine(db_uri).connect() as conn:
        stored = conn.execute(
            sa.text("SELECT content FROM session_journal_entries WHERE conversation_id = :id"),
            {"id": bytes.fromhex(SESSION)},
        ).scalars()
        assert {bytes(value)[:2] for value in stored} == {b"\x00\x02"}
    with pytest.raises(ValueError, match="decryptor"):
        SessionJournalStore(db_uri).list_entries(SESSION)

    # The limit counts the encrypted envelope, not just the compressed text.
    bloated = _SealedJournal(db_uri, overhead=MAX_STORED_VALUE_BYTES)
    with pytest.raises(JournalEntryTooLargeError):
        _note(bloated, "k4")


def test_a_full_journal_refuses_new_entries_but_returns_retried_ones(
    journal: SessionJournalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 3)
    journal.append(SESSION, "plan", _plan("a"), idempotency_key="k0", start_run=False)
    _note(journal, "k1")
    _note(journal, "k2")
    with pytest.raises(JournalFullError):
        _note(journal, "k3")
    assert _note(journal, "k1").created is False
    assert [entry.position for entry in journal.list_entries(SESSION).entries] == [0, 1, 2]
    # A continued occurrence needs room for its boundary, copied plan and status.
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 5)
    with pytest.raises(JournalFullError):
        journal.append(
            SESSION,
            "status",
            {"status": "started"},
            idempotency_key="next-run",
            scheduled_task_run_id=RUN,
        )
    assert [entry.position for entry in journal.list_entries(SESSION).entries] == [0, 1, 2]
    monkeypatch.setattr(session_journal_store, "JOURNAL_MAX_ENTRIES", 6)
    next_run = journal.append(
        SESSION,
        "status",
        {"status": "started"},
        idempotency_key="next-run",
        scheduled_task_run_id=RUN,
    )
    retry = journal.append(
        SESSION,
        "status",
        {"status": "started"},
        idempotency_key="next-run",
        scheduled_task_run_id=RUN,
    )
    assert next_run.entry.position == 5
    assert retry.entry == next_run.entry and not retry.created


@pytest.mark.parametrize(
    ("count", "duplicates", "chunk_sizes"),
    [
        (0, False, []),
        (1, False, [1]),
        (199, False, [199]),
        (200, False, [200]),
        (201, False, [200, 1]),
        (450, False, [200, 200, 50]),
        (200, True, [200]),
        (450, True, [200, 200, 50]),
    ],
)
def test_delete_journal_heads_parity_and_sql_budget(
    db_uri: str, count: int, duplicates: bool, chunk_sizes: list[int]
) -> None:
    from uuid import UUID

    from omnigent.db.db_models import SqlSessionJournalHead, current_workspace_id, workspace_scope
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    engine = get_or_create_engine(db_uri)
    heads = SqlSessionJournalHead.__table__
    ws = current_workspace_id()
    ids = [f"abcdef{index:026x}" for index in range(count)]
    requested = [str(UUID(cid)).upper() for cid in reversed(ids)]
    if duplicates:
        requested.extend([requested[0], ids[0], ids[-1].upper(), f"conv_{ids[1]}"])

    # Leave holes in the target workspace, including IDs present only in its neighbor.
    rows = [
        (workspace, cid, index + 1)
        for workspace in (ws, ws + 1)
        for index, cid in enumerate([*ids, SESSION, OTHER])
        if workspace == ws or index >= count or index % 7 != 3
    ]
    with engine.begin() as connection:
        connection.execute(
            heads.insert(),
            [
                {"workspace_id": workspace, "conversation_id": cid, "next_position": position}
                for workspace, cid, position in rows
            ],
        )
    expected = {row for row in rows if row[0] == ws or row[1] in (SESSION, OTHER)}

    def run_delete(enabled: bool) -> set[tuple[int, str, int]]:
        features = {Feature.BOUNDED_STORE_READS_P2} if enabled else set()
        # Closing each uncommitted session restores the same heads for the next flag state.
        with (
            workspace_scope(ws + 1),
            serving_features(features),
            sa.orm.Session(engine) as session,
        ):
            sizes = []

            @sa.event.listens_for(session.connection(), "before_cursor_execute")
            def capture_sizes(_conn, _cursor, sql, parameters, _context, _many):
                if sql.startswith("DELETE"):
                    sizes.append(len(parameters) - 1)  # One bind is the workspace.

            with recorded_statements(engines=[engine]) as statements:
                assert session_journal_store.delete_journal_heads(session, requested) is None
            assert len(statements) == (len(chunk_sizes) if enabled else 1)
            assert all(sql.startswith("DELETE") for sql in statements)
            if enabled:
                assert sizes == chunk_sizes
            else:
                assert "/*+ INDEX" not in statements[0]
                assert sizes == [len(requested)]
            return set(session.execute(sa.select(heads)).tuples())

    off = run_delete(False)
    assert run_delete(True) == off == expected


@pytest.mark.parametrize("enabled", [False, True])
def test_delete_journal_heads_rejects_malformed_ids(db_uri: str, enabled: bool) -> None:
    from omnigent.server.feature_flags import Feature
    from omnigent.util.uuid import InvalidUuidError
    from tests._helpers.import_host_harness import serving_features

    features = {Feature.BOUNDED_STORE_READS_P2} if enabled else set()
    with serving_features(features), sa.orm.Session(get_or_create_engine(db_uri)) as session:
        with pytest.raises(sa.exc.StatementError) as error:
            session_journal_store.delete_journal_heads(session, [SESSION, "not-a-uuid", SESSION])
        assert isinstance(error.value.orig, InvalidUuidError)


def test_delete_journal_heads_d1_raw_bind_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import sqlite3
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db.db_models import SqlSessionJournalHead, current_workspace_id
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _D1_BASE, _TXN_KEYWORDS, _d1_response

    monkeypatch.setenv("CF_D1_BASE_URL", _D1_BASE)
    ids = [f"{index + 1:032x}" for index in range(105)]
    heads = SqlSessionJournalHead.__table__
    bind_counts = []
    deleted = []

    def handle_raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql, params = body["sql"], body.get("params", [])
        assert len(params) <= 100, sql
        operation = sql.split()[0].upper()
        if operation in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        cursor = backing.execute(sql, params)
        if operation == "DELETE":
            assert params[0] == current_workspace_id()
            bind_counts.append(len(params))
            deleted.append(cursor.rowcount)
        columns = [column[0] for column in cursor.description or ()]
        return httpx.Response(200, json=_d1_response(columns, cursor.fetchall()))

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        router.post(f"{_D1_BASE}/raw").mock(side_effect=handle_raw)
        engine = sa.create_engine("cloudflare_d1://acct:token@db")
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            heads.create(engine)
            with sa.orm.Session(engine) as session:
                session.execute(
                    heads.insert(),
                    [{"conversation_id": cid, "next_position": 1} for cid in [*ids, OTHER]],
                )
                with serving_features({Feature.BOUNDED_STORE_READS_P2}):
                    session_journal_store.delete_journal_heads(session, ids)
                assert deleted == [99, 6]
                assert bind_counts == [100, 7]
                assert session.scalars(sa.select(heads.c.conversation_id)).all() == [OTHER]
        finally:
            engine.dispose()


@pytest.mark.parametrize("enabled", [False, True])
def test_delete_journal_heads_mysql_primary_hint(db_uri: str, enabled: bool) -> None:
    from sqlalchemy.dialects import mysql

    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    features = {Feature.BOUNDED_STORE_READS_P2} if enabled else set()
    compiled = []
    with serving_features(features), sa.orm.Session(get_or_create_engine(db_uri)) as session:

        @sa.event.listens_for(session, "do_orm_execute")
        def compile_mysql(state):
            compiled.append(str(state.statement.compile(dialect=mysql.dialect())))

        session_journal_store.delete_journal_heads(session, [f"{i:032x}" for i in range(201)])

    assert len(compiled) == (2 if enabled else 1)
    for sql in compiled:
        assert "FORCE INDEX" not in sql.upper()
        if enabled:
            assert sql.startswith("DELETE /*+ INDEX(session_journal_heads PRIMARY) */ FROM ")
        else:
            assert sql.startswith("DELETE FROM session_journal_heads ")
