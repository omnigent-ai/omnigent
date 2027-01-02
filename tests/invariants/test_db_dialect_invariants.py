"""Store tables and reads must compile, in the expected shape, for every dialect."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlConversation,
    SqlInboxItem,
    SqlScheduledTask,
)
from omnigent.db.keyset import keyset_after
from tests.invariants import store_seeds as seeds
from tests.invariants.db_harness import (
    DIALECTS,
    DbScaleContract,
    boolean_predicates,
    capture_statements,
    compile_for_dialects,
)
from tests.invariants.test_db_scale_invariants import SCALE_CONTRACTS

_TABLES = [*ConversationBase.metadata.sorted_tables, *OmnigentBase.metadata.sorted_tables]
_CORE_TABLES = {
    "preferences",
    "conversations",
    "conversation_items",
    "inbox_items",
    "scheduled_tasks",
    "workflows",
}
# How list_conversations filters out archived rows today. PostgreSQL and MySQL
# receive ``IS false``; update this together with the store if it moves to ``= false``.
ARCHIVED_FILTER = {"sqlite": ["IS 0"], "postgresql": ["IS false"], "mysql": ["IS false"]}


def _reads(contract: DbScaleContract, db_uri: str) -> list[Any]:
    """Run *contract*'s operation and return the reads it executed, as constructs."""
    store = contract.setup_store(db_uri)
    contract.seed_target(store)
    captured = capture_statements(contract.engines(store), lambda: contract.operation(store))
    return [
        statement
        for statement in captured.statements
        if isinstance(statement, sa.sql.Select | sa.sql.CompoundSelect)
    ]


@pytest.mark.parametrize("dialect", sorted(DIALECTS))
def test_store_tables_and_indexes_compile(dialect: str) -> None:
    assert {table.name for table in _TABLES} >= _CORE_TABLES
    for table in _TABLES:
        ddl = compile_for_dialects(CreateTable(table), [dialect])[dialect]
        assert ddl.lstrip().startswith("CREATE TABLE"), table.name
        for index in sorted(table.indexes, key=lambda index: str(index.name)):
            created = compile_for_dialects(CreateIndex(index), [dialect])[dialect]
            assert str(index.name) in created, (table.name, index.name)


@pytest.mark.parametrize("contract", SCALE_CONTRACTS, ids=lambda contract: contract.name)
def test_store_reads_compile_for_every_dialect(contract: DbScaleContract, db_uri: str) -> None:
    reads = _reads(contract, db_uri)
    assert reads, "the operation executed no read to check"
    bounded = 0
    for statement in reads:
        compiled = compile_for_dialects(statement)
        assert set(compiled) == set(DIALECTS)
        limited = {name for name, sql in compiled.items() if " LIMIT " in sql}
        # A page bound must survive on every dialect, not only the one under test.
        assert limited in (set(), set(DIALECTS)), compiled
        bounded += bool(limited)
    assert bounded, "no read of the operation carries a LIMIT"


def test_archived_filter_keeps_its_shape_per_dialect(db_uri: str) -> None:
    store = seeds.conversation_store(db_uri)
    seeds.add_conversations(store, [seeds.BASE_TIME])
    captured = capture_statements(
        seeds.conversation_engines(store),
        lambda: store.list_conversations(limit=3, sort_by="updated_at"),
    )
    (page,) = captured.selects_from("conversations")
    compiled = compile_for_dialects(page)
    shapes = {name: boolean_predicates(sql, "archived") for name, sql in compiled.items()}
    assert shapes == ARCHIVED_FILTER


def test_boolean_predicates_tell_equality_from_is() -> None:
    """``col = false`` can seek an index on MySQL where ``col IS false`` may not."""
    equality = sa.select(SqlConversation.id).where(SqlConversation.archived == sa.false())
    identity = sa.select(SqlConversation.id).where(SqlConversation.archived.is_(False))
    negated = sa.select(SqlConversation.id).where(SqlConversation.archived.is_not(True))
    assert boolean_predicates(compile_for_dialects(equality)["mysql"], "archived") == ["= false"]
    assert boolean_predicates(compile_for_dialects(identity)["mysql"], "archived") == ["IS false"]
    assert boolean_predicates(compile_for_dialects(negated)["postgresql"], "archived") == [
        "IS NOT true"
    ]
    assert boolean_predicates(compile_for_dialects(equality)["sqlite"], "archived") == ["= 0"]
    assert boolean_predicates("SELECT 1 WHERE unarchived = false", "archived") == []


def test_workflow_page_pins_its_index_on_mysql_only(db_uri: str) -> None:
    contract = next(c for c in SCALE_CONTRACTS if c.name == "workflow.list_page")
    (page,) = _reads(contract, db_uri)
    compiled = compile_for_dialects(page)
    assert "FROM workflows FORCE INDEX (uq_workflows_user_id_name)" in compiled["mysql"]
    assert "FORCE INDEX" not in compiled["sqlite"] + compiled["postgresql"]


def test_mysql_cursor_predicates_use_scalar_ranges(db_uri: str) -> None:
    """MySQL does not seek an index on a row-value comparison, so its cursors avoid one."""
    cursor = (seeds.BASE_TIME, seeds.row_id(4, 0))
    inbox = seeds.inbox_store(db_uri)
    mysql_inbox = copy.copy(inbox)
    mysql_inbox._engine = SimpleNamespace(dialect=mysql.dialect())
    task_columns = (SqlScheduledTask.created_at, SqlScheduledTask.id)
    row_value = {
        "inbox": inbox._before_cursor(cursor),
        "tasks": keyset_after("postgresql", task_columns, cursor),
    }
    scalar = {
        "inbox": mysql_inbox._before_cursor(cursor),
        "tasks": keyset_after("mysql", task_columns, cursor),
    }
    if inbox._engine.dialect.name != "mysql":
        for name, predicate in row_value.items():
            sql = compile_for_dialects(predicate, ["postgresql"])["postgresql"]
            assert sql.startswith("("), (name, sql)
            assert " OR " not in sql, (name, sql)
    for name, predicate in scalar.items():
        sql = compile_for_dialects(predicate, ["mysql"])["mysql"]
        assert " OR " in sql and " AND " in sql, (name, sql)
        assert not sql.startswith("(inbox_items.created_at, "), (name, sql)
        assert not sql.startswith("(scheduled_tasks.created_at, "), (name, sql)
    assert SqlInboxItem.created_at.key in str(scalar["inbox"])


def test_compile_for_dialects_names_its_dialects() -> None:
    statement = sa.select(SqlConversation.id).limit(1)
    assert list(compile_for_dialects(statement)) == ["sqlite", "postgresql", "mysql"]
    with pytest.raises(KeyError):
        compile_for_dialects(statement, ["oracle"])
