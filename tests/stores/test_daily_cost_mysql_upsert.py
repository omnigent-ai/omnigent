"""MySQL statement shape for daily-cost upserts and the usage row lock.

The MySQL branches are exercised against a fake session whose bind reports
the ``mysql`` dialect, so the captured statements can be compiled with the
MySQL dialect without a MySQL server.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql

from omnigent.stores.conversation_store import sqlalchemy_store
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
    SqlConversationMetadata,
)


class _FakeScalars:
    def __init__(self, value: Any) -> None:
        self._value = value

    def first(self) -> Any:
        return self._value


class _FakeMySqlSession:
    """Records executed statements; reports the ``mysql`` dialect."""

    def __init__(self, scalar_result: Any = None) -> None:
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
        self.executed: list[Any] = []
        self.scalar_queries: list[Any] = []
        self._scalar_result = scalar_result

    def execute(self, statement: Any) -> SimpleNamespace:
        self.executed.append(statement)
        return SimpleNamespace(rowcount=1)

    def scalars(self, query: Any) -> _FakeScalars:
        self.scalar_queries.append(query)
        return _FakeScalars(self._scalar_result)


def _run_against(
    monkeypatch: pytest.MonkeyPatch, session: _FakeMySqlSession
) -> Callable[..., Any]:
    """Route ``run_write_transaction`` to *session* and skip account checks."""

    def fake_run(_session_maker: Any, _name: str, callback: Callable[[Any], Any], **_: Any) -> Any:
        return callback(session)

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", fake_run)
    monkeypatch.setattr(sqlalchemy_store, "require_active_account", lambda *_a, **_k: None)
    return fake_run


def _mysql_sql(statement: Any) -> str:
    return str(statement.compile(dialect=mysql.dialect()))


@pytest.fixture()
def store(tmp_path: Any) -> SqlAlchemyConversationStore:
    """A real store; ``run_write_transaction`` is patched per test to capture SQL."""
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'usage.db'}")


def test_add_daily_cost_mysql_upsert_increments_atomically(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    session = _FakeMySqlSession()
    _run_against(monkeypatch, session)

    store.add_daily_cost("alice@example.com", "2026-06-05", 0.25)

    assert len(session.executed) == 1
    sql = _mysql_sql(session.executed[0])
    assert "INSERT INTO user_daily_cost" in sql
    assert "ON DUPLICATE KEY UPDATE" in sql
    # The increment reads the stored value, not the incoming one, so it is atomic.
    assert "cost_usd = (user_daily_cost.cost_usd + VALUES(cost_usd))" in sql
    assert "ON CONFLICT" not in sql


def test_add_daily_cost_mysql_skips_non_positive_delta(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    session = _FakeMySqlSession()
    _run_against(monkeypatch, session)

    store.add_daily_cost("alice@example.com", "2026-06-05", 0.0)

    assert session.executed == []


def test_set_daily_ask_approved_mysql_preserves_cost(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    session = _FakeMySqlSession()
    _run_against(monkeypatch, session)

    store.set_daily_ask_approved("alice@example.com", "2026-06-05", 2.0)

    assert len(session.executed) == 1
    sql = _mysql_sql(session.executed[0])
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "ask_approved_usd = VALUES(ask_approved_usd)" in sql
    # cost_usd may appear in the INSERT values only, never in the conflict update.
    assert "cost_usd" not in sql.split("ON DUPLICATE KEY UPDATE", 1)[1]


def test_increment_session_usage_locks_only_the_usage_column(
    monkeypatch: pytest.MonkeyPatch, store: SqlAlchemyConversationStore
) -> None:
    session = _FakeMySqlSession(scalar_result=None)
    _run_against(monkeypatch, session)
    store._meta_supports_for_update = True

    store.increment_session_usage("conv-1", {"input_tokens": 3})

    (lock_query,) = session.scalar_queries
    compiled = _mysql_sql(lock_query)
    tokens = compiled.split()
    assert tokens[:2] == ["SELECT", "omnigent_conversation_metadata.session_usage"]
    assert tokens[2] == "FROM"
    assert compiled.endswith("FOR UPDATE")


def test_increment_session_usage_adds_delta_to_existing_totals(
    store: SqlAlchemyConversationStore,
) -> None:
    conversation = store.create_conversation()

    store.increment_session_usage(conversation.id, {"input_tokens": 3, "output_tokens": 1})
    totals = store.increment_session_usage(conversation.id, {"input_tokens": 4})

    assert totals["input_tokens"] == 7
    assert totals["output_tokens"] == 1
    with store._session("test_read_usage") as session:
        stored = session.scalars(
            select(SqlConversationMetadata.session_usage).where(
                SqlConversationMetadata.id == conversation.id
            )
        ).one()
    assert stored is not None
    assert json.loads(stored) == totals
