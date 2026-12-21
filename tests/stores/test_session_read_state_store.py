"""Stored session read state against the suite's real database backend."""

import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.dialects import mysql
from sqlalchemy.dialects.mysql.mariadb import MariaDBDialect
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session

from omnigent.db.db_models import workspace_scope
from omnigent.errors import OmnigentError
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.stores import session_read_state_store
from omnigent.stores.session_read_state_store import SessionReadStateStore, StoredReadState
from tests._helpers.statements import recorded_statements


@pytest.fixture
def store(db_uri: str) -> SessionReadStateStore:
    return SessionReadStateStore(db_uri)


def test_state_is_read_back_per_user_and_workspace_in_the_callers_spelling(
    store: SessionReadStateStore,
) -> None:
    session = uuid.uuid4()
    other = uuid.uuid4()
    assert store.put("alice", str(session), last_seen=10, unread=True, revision=1_000) == 1_000
    store.put(None, session.hex, last_seen=20, unread=False, revision=2_000)
    with workspace_scope(101):
        store.put("alice", session.hex, last_seen=30, unread=False, revision=3_000)

    assert store.get_many("alice", [str(session), session.hex, str(other)]) == {
        str(session): StoredReadState(last_seen=10, unread=True, revision=1_000),
        session.hex: StoredReadState(last_seen=10, unread=True, revision=1_000),
    }
    assert store.get_many(None, [str(session)]) == {
        str(session): StoredReadState(last_seen=20, unread=False, revision=2_000)
    }
    assert store.get_many("bob", [str(session)]) == {}
    with workspace_scope(101):
        assert store.get_many("alice", [str(session)])[str(session)].last_seen == 30


def test_reading_more_than_500_sessions_reads_500_a_query(
    db_uri: str, store: SessionReadStateStore
) -> None:
    sessions = sorted(uuid.uuid4().hex for _ in range(501))
    for session in (sessions[0], sessions[-1]):
        store.put("alice", session, last_seen=1, unread=True, revision=1)

    with recorded_statements(db_uri) as statements:
        assert sorted(store.get_many("alice", sessions)) == [sessions[0], sessions[-1]]
    assert len([sql for sql in statements if "session_read_states" in sql]) == 2


def test_values_the_table_cannot_hold_are_not_stored(store: SessionReadStateStore) -> None:
    session = str(uuid.uuid4())
    long_reader = "a" * 129

    assert store.put("alice", "conv_a", last_seen=1, unread=False, revision=1) is None
    assert store.put(long_reader, session, last_seen=1, unread=False, revision=1) is None
    assert store.put("alice", session, last_seen=2**63, unread=False, revision=1) is None
    assert store.get_many("alice", ["conv_a", session]) == {}
    assert store.get_many(long_reader, [session]) == {}


@pytest.mark.parametrize(
    ("proposed", "expected"), [(5_000, 9_001), (9_000, 9_001), (12_000, 12_000)]
)
def test_a_rewrite_always_raises_the_revision(
    store: SessionReadStateStore, proposed: int, expected: int
) -> None:
    session = str(uuid.uuid4())
    store.put("alice", session, last_seen=1, unread=True, revision=9_000)

    assert store.put("alice", session, last_seen=2, unread=False, revision=proposed) == expected
    assert store.get_many("alice", [session])[session] == StoredReadState(
        last_seen=2, unread=False, revision=expected
    )


def test_deleting_a_session_removes_only_its_rows_in_the_current_workspace(
    store: SessionReadStateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_read_state_store, "_BATCH_SIZE", 1)
    session, kept = str(uuid.uuid4()), str(uuid.uuid4())
    for reader in ("alice", "bob"):
        store.put(reader, session, last_seen=1, unread=True, revision=1)
        store.put(reader, kept, last_seen=1, unread=True, revision=1)
    with workspace_scope(101):
        store.put("alice", session, last_seen=1, unread=True, revision=1)

    store.delete_session(session)

    for reader in ("alice", "bob"):
        assert list(store.get_many(reader, [session, kept])) == [kept]
    with workspace_scope(101):
        assert list(store.get_many("alice", [session])) == [session]


def test_a_deleted_account_cannot_write_read_state(
    db_uri: str, store: SessionReadStateStore
) -> None:
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", "test-password-hash")
    assert accounts.delete_user("alice") is True

    with pytest.raises(OmnigentError, match="revoked"):
        store.put("alice", str(uuid.uuid4()), last_seen=1, unread=True, revision=1)


@pytest.mark.parametrize("dialect", [mysql.dialect(), MariaDBDialect()], ids=lambda d: d.name)
def test_mysql_and_mariadb_upsert_on_duplicate_key(dialect: Dialect) -> None:
    session = cast(Session, SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=dialect)))
    values = {"workspace_id": 0, "user_id": "alice", "session_id": uuid.uuid4()}
    statement = session_read_state_store._upsert(
        session, {**values, "last_seen": 1, "unread": True, "revision": 1}
    )

    assert "ON DUPLICATE KEY UPDATE" in str(statement.compile(dialect=dialect))
