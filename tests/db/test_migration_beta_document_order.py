"""Oldest-first document index rollout, retry and bounded query plans."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc, SqlBetaFactoryEvent
from omnigent.db.db_models import SqlConversationItem, SqlProjectTicketSession
from omnigent.db.utils import _get_current_db_revision
from omnigent.stores.conversation_store import MAX_PENDING_INPUTS, PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.db.test_migration_beta_events_purge_index import _migrate
from tests.db.test_migration_beta_events_purge_index import engine as engine

_PREVIOUS = "46dcd45ae38a"
_REVISION = "c4e8a136d702"
_INDEX = "ix_beta_factory_docs_oldest"


@pytest.fixture(params=["documents", "ticket-sessions", "pending-inputs"])
def ordered_index(request):
    if request.param == "pending-inputs":
        return (
            SqlConversationItem.__table__,
            {
                "workspace_id": 7,
                "conversation_id": "a" * 32,
                "id": "b" * 32,
                "response_id": PENDING_INPUT_RESPONSE_ID,
                "created_at": 42,
                "status": 2,
                "position": 0,
                "type": 1,
                "data": "{}",
                "search_text": "",
                "created_by": None,
            },
            "oe1a2b3c4d5f",
            "5edec2531dd2",
            "ix_conversation_items_response_position",
            ["workspace_id", "conversation_id", "response_id", "position", "id", "created_at"],
        )
    if request.param == "ticket-sessions":
        return (
            SqlProjectTicketSession.__table__,
            {
                "workspace_id": 7,
                "project_id": "a" * 32,
                "ticket_id": "b" * 32,
                "session_id": "c" * 32,
                "involvement": None,
                "created_at": 42,
            },
            "c4e8a136d702",
            "e65ac7910b42",
            "ix_project_ticket_sessions_created",
            ["workspace_id", "project_id", "ticket_id", "created_at", "session_id"],
        )
    return (
        SqlBetaFactoryDoc.__table__,
        {
            "workspace_id": 7,
            "project_id": "a" * 32,
            "kind": 3,
            "doc_key": b"session",
            "payload": {"v": 1},
            "updated_at": 42,
            "expires_day": None,
        },
        _PREVIOUS,
        _REVISION,
        _INDEX,
        ["workspace_id", "project_id", "kind", "updated_at", "doc_key"],
    )


def test_postgres_rebuilds_an_invalid_oldest_index(
    db_uri: str, engine: Engine, ordered_index
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL concurrent index recovery")
    docs, row, previous, revision, index_name, columns = ordered_index
    with engine.begin() as connection:
        connection.execute(docs.insert(), row)
        connection.execute(
            sa.text(
                "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(:name)"
            ),
            {"name": index_name},
        )
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :revision"), {"revision": previous}
        )
    _migrate(db_uri, engine, command.upgrade, revision)
    indexes = {index["name"]: index for index in sa.inspect(engine).get_indexes(docs.name)}
    assert indexes[index_name]["column_names"] == columns
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": index_name},
            ).scalar_one()
            is True
        )
        assert [dict(item._mapping) for item in connection.execute(sa.select(docs))] == [row]


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_oldest_index_retries_unstamped_ddl_without_losing_documents(
    db_uri: str, engine: Engine, monkeypatch: pytest.MonkeyPatch, direction: str, ordered_index
) -> None:
    docs, row, previous, revision, index_name, _columns = ordered_index
    with engine.begin() as connection:
        connection.execute(docs.insert(), row)
    _migrate(db_uri, engine, command.downgrade, previous)
    assert not sa.inspect(engine).has_index(docs.name, index_name)
    upgrading = direction == "upgrade"
    start, target = (previous, revision) if upgrading else (revision, previous)
    step = command.upgrade if upgrading else command.downgrade
    _migrate(db_uri, engine, command.upgrade, start)
    with monkeypatch.context() as patch:
        patch.setattr(
            HeadMaintainer,
            "update_to_step",
            Mock(side_effect=OperationalError("stamp", {}, RuntimeError("lost connection"))),
        )
        with pytest.raises(OperationalError):
            _migrate(db_uri, engine, step, target)
    assert _get_current_db_revision(engine) == start
    _migrate(db_uri, engine, step, target)
    assert _get_current_db_revision(engine) == target
    assert sa.inspect(engine).has_index(docs.name, index_name) is upgrading
    if docs.name == "beta_factory_docs":
        assert sa.inspect(engine).has_index(docs.name, "ix_beta_factory_docs_expiry")
    with engine.connect() as connection:
        assert [dict(item._mapping) for item in connection.execute(sa.select(docs))] == [row]


def _pending_statement(db_uri: str, conversation_id: str, workload: str) -> tuple[str, Any]:
    """Return the driver statement and parameters of a production pending-input read."""
    store = SqlAlchemyConversationStore(db_uri)
    executed: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        executed.append((statement, parameters))

    sa.event.listen(store._conv_engine, "before_cursor_execute", record)
    try:
        if workload == "pending-settle":
            store.settle_pending_inputs(conversation_id)
        else:
            store.list_pending_inputs_page(conversation_id, after=0, limit=20)
    finally:
        sa.event.remove(store._conv_engine, "before_cursor_execute", record)
    [read] = [entry for entry in executed if "FROM conversation_items" in entry[0]]
    return read


@pytest.mark.parametrize(
    "workload",
    ["attention", "stream", "all-streams", "ticket-sessions", "pending-inputs", "pending-settle"],
)
def test_retention_and_eviction_plans_use_ordered_indexes(
    db_uri: str, engine: Engine, workload: str
) -> None:
    docs, events = SqlBetaFactoryDoc, SqlBetaFactoryEvent
    conversation_id = "a" * 32
    statement: tuple[str, Any] | None = None
    if workload.startswith("pending-"):
        statement = _pending_statement(db_uri, conversation_id, workload)
        with engine.begin() as connection:
            connection.execute(
                sa.insert(SqlConversationItem),
                [
                    {
                        "workspace_id": 0,
                        "conversation_id": conversation_id,
                        "id": f"{index + 1:032x}",
                        # A long history must not be scanned to find the queued tail.
                        "response_id": PENDING_INPUT_RESPONSE_ID
                        if index >= 1000 - MAX_PENDING_INPUTS
                        else "turn",
                        "created_at": index,
                        "status": 2,
                        "position": index,
                        "type": 1,
                        "data": "{}",
                        "search_text": "",
                    }
                    for index in range(1000)
                ],
            )
        if engine.dialect.name == "cockroachdb":
            # A full-row page needs fresh row counts; CockroachDB collects them outside
            # an explicit transaction.
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql("ANALYZE conversation_items")
    with engine.begin() as connection:
        if workload.startswith("pending-"):
            expected, table = "ix_conversation_items_response_position", "conversation_items"
        elif workload == "ticket-sessions":
            links = SqlProjectTicketSession
            connection.execute(
                sa.insert(links),
                [
                    {
                        "workspace_id": 7,
                        "project_id": "a" * 32,
                        "ticket_id": "b" * 32,
                        "session_id": f"{index + 1:032x}",
                        "created_at": index,
                    }
                    for index in range(1000)
                ],
            )
            query = (
                sa.select(links.session_id)
                .where(
                    links.workspace_id == 7,
                    links.project_id == "a" * 32,
                    links.ticket_id == "b" * 32,
                    links.created_at < 500,
                )
                .order_by(links.created_at.desc(), links.session_id.desc())
                .limit(20)
            )
            expected, table = "ix_project_ticket_sessions_created", links.__tablename__
        elif workload == "attention":
            connection.execute(
                sa.insert(docs),
                [
                    {
                        "workspace_id": 7,
                        "project_id": "a" * 32,
                        "kind": 3,
                        "doc_key": f"session{index:04d}".encode(),
                        "payload": {"v": 1},
                        "updated_at": index,
                        "expires_day": 20_000,
                    }
                    for index in range(1000)
                ],
            )
            query = (
                sa.select(docs.doc_key)
                .where(docs.workspace_id == 7, docs.project_id == "a" * 32, docs.kind == 3)
                .order_by(docs.updated_at, docs.doc_key)
                .limit(1)
            )
            expected, table = _INDEX, docs.__tablename__
        else:
            connection.execute(
                sa.insert(events),
                [
                    {
                        "workspace_id": 7,
                        "project_id": "a" * 32,
                        # A quiet stream must not scan other streams' expired rows.
                        "stream": 2 if index >= 990 else 0,
                        "day": index,
                        "id": f"{index + 1:032x}",
                        "payload": {"v": 1},
                        "created_at": index,
                    }
                    for index in range(1000)
                ],
            )
            keys = (events.day, events.workspace_id, events.project_id, events.stream, events.id)
            query = sa.select(*keys).where(events.day < 500).order_by(*keys).limit(2)
            expected, table = "ix_beta_factory_events_purge", events.__tablename__
            if workload == "stream":
                query = query.where(events.stream == 2)
                expected += "_by_stream"
        dialect = engine.dialect.name
        if dialect == "postgresql":
            connection.execute(sa.text(f"ANALYZE {table}"))
        if statement is None:
            compiled = query.compile(dialect=engine.dialect)
            params = {
                name: compiled._bind_processors.get(name, lambda value: value)(value)
                for name, value in compiled.params.items()
            }
            parameters = (
                tuple(params[name] for name in compiled.positiontup)
                if compiled.positiontup
                else params
            )
            statement = (str(compiled), parameters)
        prefix = "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN "
        rows = connection.exec_driver_sql(prefix + statement[0], statement[1]).all()
        plan = "\n".join(str(tuple(row)) for row in rows)
    if dialect == "sqlite":
        filters = {
            "attention": "workspace_id=? AND project_id=? AND kind=?",
            "ticket-sessions": "workspace_id=? AND project_id=? AND ticket_id=? AND created_at<?",
            "stream": "stream=? AND day<?",
            "all-streams": "day<?",
            "pending-inputs": (
                "workspace_id=? AND conversation_id=? AND response_id=? AND position>?"
            ),
            "pending-settle": "workspace_id=? AND conversation_id=? AND response_id=?",
        }[workload]
        assert re.search(rf"\bSEARCH {table}\b", plan), plan
        assert f"({filters})" in plan, plan
    if dialect == "mysql":
        assert expected in {row._mapping["key"] for row in rows}, plan
    else:
        assert re.search(rf"\b{re.escape(expected)}\b", plan), plan
    if workload == "pending-settle" and dialect == "postgresql":
        # Settlement reads every pending row, so its limit never stops the scan early;
        # PostgreSQL may then sort those rows instead of reading them in index order.
        return
    assert not re.search(r"\bsort\b|filesort|temp b-tree", plan, re.IGNORECASE), plan
