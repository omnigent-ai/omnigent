"""Sandbox retirement against a child's approval, over two PostgreSQL connections.

Runs only when the test database is PostgreSQL (the stores-postgres CI job). On SQLite the
row-lock behaviour under test does not apply, so the tests skip.
"""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore

_OFFLINE_BEFORE_S = 1800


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


def _parent_and_child(db_uri: str, host_id: str) -> tuple[str, str]:
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation(host_id=host_id, workspace="/workspace").id
    child = conversations.create_conversation(parent_conversation_id=parent, title="child").id
    return parent, child


def test_an_approval_committed_before_the_decision_refuses_retirement(postgres_uri: str) -> None:
    host = _offline_stale_host(postgres_uri)
    parent, child = _parent_and_child(postgres_uri, host.host_id)
    SqlAlchemyConversationStore(postgres_uri).set_pending_elicitation_count(child, 1)

    tombstone = SqlAlchemyConversationStore(postgres_uri).retire_idle_run_sandbox(
        host.host_id,
        expected_host=host,
        conversation_id=parent,
        offline_before=int(time.time()) - _OFFLINE_BEFORE_S,
    )

    assert tombstone is None
    assert HostStore(postgres_uri).get_host(host.host_id) is not None


def test_an_approval_written_mid_check_waits_for_the_retirement_to_finish(
    postgres_uri: str,
) -> None:
    """The retirement locks the child's metadata row, so a concurrent approval blocks on it."""
    host = _offline_stale_host(postgres_uri)
    parent, child = _parent_and_child(postgres_uri, host.host_id)
    approval_started = threading.Event()
    approval_done = threading.Event()

    def approve() -> None:
        approval_started.set()
        SqlAlchemyConversationStore(postgres_uri).set_pending_elicitation_count(child, 1)
        approval_done.set()

    writer = threading.Thread(target=approve)

    def hold_at_the_commit_point(**_: object) -> bool:
        # Runs after every lock is taken and every check has passed, just before the commit.
        writer.start()
        assert approval_started.wait(10)
        assert not approval_done.wait(1.0), (
            "the child's approval committed under the retirement's lock"
        )
        return True

    tombstone = SqlAlchemyConversationStore(postgres_uri).retire_idle_run_sandbox(
        host.host_id,
        expected_host=host,
        conversation_id=parent,
        offline_before=int(time.time()) - _OFFLINE_BEFORE_S,
        within_budget=hold_at_the_commit_point,
    )

    # The decision saw no approval, so the host is retired. The approval then commits.
    assert tombstone is not None
    writer.join(10)
    assert approval_done.is_set()
