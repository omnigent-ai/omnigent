"""Sandbox retirement against a concurrent approval or input, over two PostgreSQL connections.

Runs only when the test database is PostgreSQL (the stores-postgres CI job). On SQLite the
row-lock behaviour under test does not apply, so the tests skip.

The writer is synchronised at the database boundary: the retirement holds its locks at the
commit point, and the test waits until the writer's backend shows as blocked on a lock in
pg_stat_activity before the retirement commits.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import text, update

from omnigent.db.db_models import SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import MessageData
from omnigent.entities.conversation import NewConversationItem
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore

_OFFLINE_BEFORE_S = 1800
_LOCK_WAIT_TIMEOUT_S = 15.0


@pytest.fixture
def postgres_uri(db_uri: str) -> str:
    if not db_uri.startswith("postgresql"):
        pytest.skip("row-lock behaviour needs a PostgreSQL test database")
    return db_uri


def _offline_stale_host(db_uri: str):
    hosts = HostStore(db_uri)
    host_id = uuid.uuid4().hex
    hosts.register_managed_host(
        host_id=host_id,
        name=f"box-{host_id[:12]}",
        user_id="local",
        token="test-token",
        provider="modal",
        sandbox_id=f"sb-{host_id[:12]}",
        token_expires_at=int(time.time()) + 3600,
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(SqlHost.host_id == host_id)
            .values(
                status=encode_host_status("offline"),
                updated_at=int(time.time()) - 2 * _OFFLINE_BEFORE_S,
            )
        )
    return hosts.get_host(host_id)


def _parent_with_child_and_side_chat(db_uri: str, host_id: str) -> tuple[str, str, str]:
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation(host_id=host_id, workspace="/workspace").id
    child = conversations.create_conversation(parent_conversation_id=parent, title="child").id
    side_chat = conversations.create_conversation(side_chat_parent_id=parent).id
    return parent, child, side_chat


def _pending_input(text_value: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        stable_id=uuid.uuid4().hex,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text_value}]),
    )


@contextmanager
def _blocked_writer(db_uri: str, writer, table_fragment: str) -> Iterator[threading.Thread]:
    """Run *writer* in a thread, and join it on exit even when an assertion fails."""
    thread = threading.Thread(target=writer, daemon=True)
    try:
        yield thread
    finally:
        thread.join(_LOCK_WAIT_TIMEOUT_S)
        assert not thread.is_alive(), f"writer on {table_fragment} did not finish"


def _wait_until_blocked_on_a_lock(db_uri: str, table_fragment: str) -> None:
    """Poll pg_stat_activity until a backend waits on a lock while touching *table_fragment*."""
    engine = get_or_create_engine(db_uri)
    deadline = time.monotonic() + _LOCK_WAIT_TIMEOUT_S
    query = text(
        """
        SELECT count(*) FROM pg_stat_activity
        WHERE datname = current_database()
          AND pid <> pg_backend_pid()
          AND wait_event_type = 'Lock'
          AND query ILIKE :fragment
        """
    )
    while time.monotonic() < deadline:
        with engine.connect() as connection:
            if connection.execute(query, {"fragment": f"%{table_fragment}%"}).scalar():
                return
        time.sleep(0.05)
    raise AssertionError(f"no backend blocked on a lock touching {table_fragment!r}")


def test_a_child_approval_written_mid_check_waits_for_the_retirement(postgres_uri: str) -> None:
    host = _offline_stale_host(postgres_uri)
    parent, child, _side_chat = _parent_with_child_and_side_chat(postgres_uri, host.host_id)
    approval_done = threading.Event()

    def approve() -> None:
        SqlAlchemyConversationStore(postgres_uri).set_pending_elicitation_count(child, 1)
        approval_done.set()

    def hold_at_the_commit_point(**_: object) -> bool:
        # Runs after every lock is taken and every check has passed, just before the commit.
        writer.start()
        _wait_until_blocked_on_a_lock(postgres_uri, "omnigent_conversation_metadata")
        assert not approval_done.is_set(), "the approval committed under the retirement's lock"
        return True

    with _blocked_writer(postgres_uri, approve, "omnigent_conversation_metadata") as writer:
        tombstone = SqlAlchemyConversationStore(postgres_uri).retire_idle_run_sandbox(
            host.host_id,
            expected_host=host,
            conversation_id=parent,
            offline_before=int(time.time()) - _OFFLINE_BEFORE_S,
            within_budget=hold_at_the_commit_point,
        )

    # The decision saw no approval, so the host is retired. The approval commits afterwards.
    assert tombstone is not None
    assert approval_done.is_set()


def test_side_chat_input_written_mid_check_waits_for_the_retirement(postgres_uri: str) -> None:
    """A side chat's input locks its own conversation row, which the retirement locks first."""
    host = _offline_stale_host(postgres_uri)
    parent, _child, side_chat = _parent_with_child_and_side_chat(postgres_uri, host.host_id)
    input_done = threading.Event()

    def send_input() -> None:
        SqlAlchemyConversationStore(postgres_uri).append(side_chat, [_pending_input("next")])
        input_done.set()

    def hold_at_the_commit_point(**_: object) -> bool:
        writer.start()
        _wait_until_blocked_on_a_lock(postgres_uri, "conversation")
        assert not input_done.is_set(), (
            "the side chat's input committed under the retirement's lock"
        )
        return True

    with _blocked_writer(postgres_uri, send_input, "conversations") as writer:
        tombstone = SqlAlchemyConversationStore(postgres_uri).retire_idle_run_sandbox(
            host.host_id,
            expected_host=host,
            conversation_id=parent,
            offline_before=int(time.time()) - _OFFLINE_BEFORE_S,
            within_budget=hold_at_the_commit_point,
        )

    # The input cannot commit between the check and the commit, so the decision saw none and the
    # host is retired. The input then commits, and the side chat is host-less.
    assert tombstone is not None
    assert input_done.is_set()
    pending = SqlAlchemyConversationStore(postgres_uri).list_pending_inputs(side_chat)
    assert len(pending) == 1
