"""Regressions for reordered pending-count notifications."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture()
def store(db_uri: str) -> Iterator[SqlAlchemyConversationStore]:
    conversations = SqlAlchemyConversationStore(db_uri)
    session_live_state.configure(conversations)
    pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)
    yield conversations
    pending_elicitations.set_count_persist_hook(None)
    flush_writes()
    session_live_state.configure(None)
    flush_writes()
    pending_elicitations.reset_for_tests()


def flush_writes() -> None:
    session_live_state.submit("test barrier", lambda: None).result(timeout=10)


def publish(conversation_id: str, elicitation_id: str = "question") -> None:
    pending_elicitations.record_publish(
        conversation_id,
        {"type": "response.elicitation_request", "elicitation_id": elicitation_id},
    )


def stored_count(store: SqlAlchemyConversationStore, conversation_id: str) -> int | None:
    return store.get_session_activity([conversation_id])[conversation_id].pending_elicitation_count


def test_late_notification_does_not_restore_an_answered_count(
    store: SqlAlchemyConversationStore,
) -> None:
    conversation_id = store.create_conversation().id
    parked = threading.Event()
    release = threading.Event()

    def pause_first(conversation_id: str, count: int) -> None:
        if count == 1 and not parked.is_set():
            parked.set()
            assert release.wait(10), "the test did not release the first notification"
        session_live_state.persist_pending_count(conversation_id, count)

    pending_elicitations.set_count_persist_hook(pause_first)
    with ThreadPoolExecutor(max_workers=1) as threads:
        first = threads.submit(publish, conversation_id)
        try:
            assert parked.wait(10), "the first notification did not reach the hook"
            pending_elicitations.resolve(conversation_id, "question")
            flush_writes()
            assert stored_count(store, conversation_id) == 0
        finally:
            release.set()
        first.result(timeout=10)
    flush_writes()
    assert stored_count(store, conversation_id) == 0

    # The skipped 1 must not suppress a genuine later change back to 1.
    publish(conversation_id, "question-again")
    flush_writes()
    assert stored_count(store, conversation_id) == 1


def test_repair_fences_an_older_notification_and_allows_a_new_one(
    store: SqlAlchemyConversationStore,
) -> None:
    conversation_id = store.create_conversation().id
    publish(conversation_id)
    flush_writes()
    assert stored_count(store, conversation_id) == 1

    parked = threading.Event()
    release = threading.Event()

    def pause_resolve(conversation_id: str, count: int) -> None:
        if count == 0:
            parked.set()
            assert release.wait(10), "the test did not release the resolve notification"
        session_live_state.persist_pending_count(conversation_id, count)

    pending_elicitations.set_count_persist_hook(pause_resolve)
    with ThreadPoolExecutor(max_workers=1) as threads:
        resolving = threads.submit(pending_elicitations.resolve, conversation_id, "question")
        try:
            assert parked.wait(10), "the resolve notification did not reach the hook"
            repair = session_live_state.reconcile_pending_count(conversation_id, 1)
            assert repair is not None and repair.result(timeout=10)
            assert stored_count(store, conversation_id) == 0
            publish(conversation_id, "question-again")
            flush_writes()
            assert stored_count(store, conversation_id) == 1
        finally:
            release.set()
        resolving.result(timeout=10)
    flush_writes()
    assert stored_count(store, conversation_id) == 1


def test_failed_write_is_dropped_and_the_next_same_count_can_write(
    store: SqlAlchemyConversationStore, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    conversation_id = store.create_conversation().id
    engine = get_or_create_engine(db_uri)
    attempts = 0

    def fail_once(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal attempts
        if statement.startswith(
            "UPDATE omnigent_conversation_metadata SET pending_elicitation_count"
        ):
            attempts += 1
            if attempts == 1:
                raise OSError("write failed")

    event.listen(engine, "before_cursor_execute", fail_once)
    try:
        publish(conversation_id)
        flush_writes()
        assert attempts == 1
        assert stored_count(store, conversation_id) is None
        assert "session live-state write failed (pending_count)" in caplog.text
        publish(conversation_id)
        flush_writes()
        assert attempts == 2
        assert stored_count(store, conversation_id) == 1
    finally:
        event.remove(engine, "before_cursor_execute", fail_once)


def test_count_ordering_is_scoped_to_each_workspace(store: SqlAlchemyConversationStore) -> None:
    conversation_id = uuid4().hex
    with workspace_scope(1):
        store.create_conversation(conversation_id=conversation_id)
        publish(conversation_id)
        flush_writes()
        assert stored_count(store, conversation_id) == 1
    with workspace_scope(2):
        store.create_conversation(conversation_id=conversation_id)
        publish(conversation_id)
        flush_writes()
        assert stored_count(store, conversation_id) == 1
        pending_elicitations.resolve(conversation_id, "question")
        flush_writes()
        assert stored_count(store, conversation_id) == 0
    with workspace_scope(1):
        assert stored_count(store, conversation_id) == 1


def test_unchanged_newer_count_still_fences_a_delayed_change(
    store: SqlAlchemyConversationStore,
) -> None:
    conversation_id = store.create_conversation().id
    publish(conversation_id)
    flush_writes()
    parked, release = threading.Event(), threading.Event()

    def pause_second(conversation_id: str, count: int) -> None:
        if count == 2:
            parked.set()
            assert release.wait(10)
        session_live_state.persist_pending_count(conversation_id, count)

    pending_elicitations.set_count_persist_hook(pause_second)
    with ThreadPoolExecutor(max_workers=1) as threads:
        delayed = threads.submit(publish, conversation_id, "second")
        try:
            assert parked.wait(10)
            pending_elicitations.resolve(conversation_id, "second")
            flush_writes()
            assert stored_count(store, conversation_id) == 1
        finally:
            release.set()
        delayed.result(timeout=10)
    flush_writes()
    assert stored_count(store, conversation_id) == 1


def test_failed_newer_count_still_fences_an_older_notification(
    store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    conversation_id = store.create_conversation().id
    parked, release = threading.Event(), threading.Event()
    engine = get_or_create_engine(db_uri)

    def pause_first(conversation_id: str, count: int) -> None:
        if count == 1 and not parked.is_set():
            parked.set()
            assert release.wait(10)
        session_live_state.persist_pending_count(conversation_id, count)

    def fail_write(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith(
            "UPDATE omnigent_conversation_metadata SET pending_elicitation_count"
        ):
            raise OSError("write failed")

    pending_elicitations.set_count_persist_hook(pause_first)
    event.listen(engine, "before_cursor_execute", fail_write)
    try:
        with ThreadPoolExecutor(max_workers=1) as threads:
            delayed = threads.submit(publish, conversation_id)
            try:
                assert parked.wait(10)
                pending_elicitations.resolve(conversation_id, "question")
                flush_writes()
                assert stored_count(store, conversation_id) is None
                event.remove(engine, "before_cursor_execute", fail_write)
            finally:
                release.set()
            delayed.result(timeout=10)
        flush_writes()
        assert stored_count(store, conversation_id) is None
        publish(conversation_id, "new-question")
        flush_writes()
        assert stored_count(store, conversation_id) == 1
    finally:
        if event.contains(engine, "before_cursor_execute", fail_write):
            event.remove(engine, "before_cursor_execute", fail_write)


def test_submission_does_not_wait_for_a_slow_database(
    store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    import asyncio

    conversation_id = store.create_conversation().id
    parked, release = threading.Event(), threading.Event()
    engine = get_or_create_engine(db_uri)

    def hold_write(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith(
            "UPDATE omnigent_conversation_metadata SET pending_elicitation_count"
        ):
            parked.set()
            assert release.wait(10)

    async def publish_on_loop() -> None:
        publish(conversation_id, "second")

    event.listen(engine, "before_cursor_execute", hold_write)
    try:
        publish(conversation_id)
        assert parked.wait(10)
        with ThreadPoolExecutor(max_workers=1) as threads:
            try:
                threads.submit(asyncio.run, publish_on_loop()).result(timeout=5)
            finally:
                release.set()
        flush_writes()
        assert stored_count(store, conversation_id) == 2
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", hold_write)


def test_unsequenced_call_does_not_reset_the_revision_watermark(
    store: SqlAlchemyConversationStore,
) -> None:
    conversation_id = store.create_conversation().id
    parked, release = threading.Event(), threading.Event()

    def pause_first(conversation_id: str, count: int) -> None:
        if count == 1:
            parked.set()
            assert release.wait(10)
        session_live_state.persist_pending_count(conversation_id, count)

    pending_elicitations.set_count_persist_hook(pause_first)
    with ThreadPoolExecutor(max_workers=1) as threads:
        delayed = threads.submit(publish, conversation_id)
        try:
            assert parked.wait(10)
            pending_elicitations.resolve(conversation_id, "question")
            flush_writes()
            session_live_state.persist_pending_count(conversation_id, 3)
            flush_writes()
            assert stored_count(store, conversation_id) == 3
        finally:
            release.set()
        delayed.result(timeout=10)
    flush_writes()
    assert stored_count(store, conversation_id) == 3


def test_reconfiguration_resets_writer_deduplication(store: SqlAlchemyConversationStore) -> None:
    conversation_id = store.create_conversation().id
    publish(conversation_id)
    flush_writes()
    store.set_pending_elicitation_count(conversation_id, 0)
    session_live_state.configure(store)
    publish(conversation_id)
    flush_writes()
    assert stored_count(store, conversation_id) == 1
