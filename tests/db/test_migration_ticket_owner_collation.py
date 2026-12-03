"""Exact ``project_tickets.owner_id`` comparison on MySQL (revision 2f989bb985f7).

Each test steps its database back to the previous revision and returns it to
head afterwards. On MySQL the tests check the column's collation, that owner ids
differing only by case or accents stay distinct, that the owner index survives
the table rebuild, and that retries after a failure run no DDL. On the other
engines the revision must not change the schema at all.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateTable

from omnigent.db.db_models import SqlProjectTicket
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision, get_or_create_engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "7a1d9c4e82b6"
_REVISION = "2f989bb985f7"
_TABLE = "project_tickets"
_INDEX = "ix_project_tickets_owner"
_INDEX_COLUMNS = ["workspace_id", "project_id", "owner_id", "stage_id", "created_at", "id"]
_EXACT = "utf8mb4_0900_bin"
_ALTER_EXACT = (
    "ALTER TABLE project_tickets MODIFY owner_id VARCHAR(256) "
    "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL"
)
_ALTER_DEFAULT = "ALTER TABLE project_tickets MODIFY owner_id VARCHAR(256) NULL"
# Pairs that MySQL's case- and accent-insensitive collations treat as equal.
_OWNERS = ("Pat@x", "pat@x", "José@x", "Jose@x", "straße@x", "strasse@x")
_DDL = re.compile(r"\s*(CREATE|ALTER|DROP)\b", re.IGNORECASE)


@pytest.fixture
def engine(db_uri: str) -> Iterator[Engine]:
    """Step the database back to the previous revision, and return it to head after the test."""
    engine = get_or_create_engine(db_uri)
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    yield engine
    _migrate_on_one_connection(engine, "head")


class _Statements:
    """Record every statement an engine sends while the context is open."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.sent: list[str] = []

    def _record(self, _conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        self.sent.append(" ".join(statement.split()))

    def __enter__(self) -> _Statements:
        sa.event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_: object) -> None:
        sa.event.remove(self.engine, "before_cursor_execute", self._record)

    @property
    def ddl(self) -> list[str]:
        return [statement for statement in self.sent if _DDL.match(statement)]


def _stamp(engine: Engine, revision: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.stamp(config, revision)
        connection.commit()


def _fail_before_stamp(*_: Any, **__: Any) -> None:
    raise RuntimeError("injected failure before the version stamp")


def _collations(engine: Engine) -> tuple[str, str]:
    """The column's collation and the table's default collation."""
    with engine.connect() as connection:
        return (
            connection.execute(
                sa.text(
                    "SELECT c.COLLATION_NAME, t.TABLE_COLLATION "
                    "FROM information_schema.COLUMNS c "
                    "JOIN information_schema.TABLES t "
                    "ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME "
                    "WHERE c.TABLE_SCHEMA = DATABASE() AND c.TABLE_NAME = :table "
                    "AND c.COLUMN_NAME = 'owner_id'"
                ),
                {"table": _TABLE},
            )
            .tuples()
            .one()
        )


def _columns(engine: Engine, table: str) -> list[tuple[Any, ...]]:
    """Each column's full MySQL definition, as ``information_schema`` reports it."""
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                sa.text(
                    "SELECT COLUMN_NAME, COLUMN_TYPE, CHARACTER_SET_NAME, COLLATION_NAME, "
                    "IS_NULLABLE, COLUMN_DEFAULT, EXTRA FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table "
                    "ORDER BY ORDINAL_POSITION"
                ),
                {"table": table},
            )
        ]


def _shape(engine: Engine) -> dict[str, Any]:
    """The ticket table's columns, indexes and checks, to show nothing changed."""
    inspector = sa.inspect(engine)
    return {
        "columns": [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in inspector.get_columns(_TABLE)
        ],
        "indexes": sorted(
            (index["name"], tuple(index["column_names"]), bool(index["unique"]))
            for index in inspector.get_indexes(_TABLE)
        ),
        "checks": sorted(
            (check["name"], " ".join(check["sqltext"].split()))
            for check in inspector.get_check_constraints(_TABLE)
        ),
        "primary_key": inspector.get_pk_constraint(_TABLE)["constrained_columns"],
    }


def _insert_owners(engine: Engine, project: bytes) -> None:
    tickets = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    rows = [
        {
            "workspace_id": 0,
            "project_id": project,
            "id": number.to_bytes(16, "big"),
            "title": b"title",
            "description": b"description",
            "stage_id": "open",
            "tags": b"[]",
            "related_ids": None,
            "latest_update": b"",
            "requested_by": None,
            "comment_count": 0,
            "next_event_position": 0,
            "created_at": number,
            "updated_at": number,
            "owner_id": owner,
        }
        for number, owner in enumerate(_OWNERS)
    ]
    with engine.begin() as connection:
        connection.execute(tickets.insert(), rows)


def _matches(engine: Engine, project: bytes, owner: str) -> list[str]:
    """Owner ids the column treats as equal to ``owner``."""
    with engine.connect() as connection:
        return sorted(
            connection.execute(
                sa.text(
                    "SELECT owner_id FROM project_tickets "
                    "WHERE workspace_id = 0 AND project_id = :project AND owner_id = :owner"
                ),
                {"project": project, "owner": owner},
            ).scalars()
        )


def _groups(engine: Engine, project: bytes) -> list[int]:
    """Ticket counts per owner group, largest first."""
    with engine.connect() as connection:
        return sorted(
            connection.execute(
                sa.text(
                    "SELECT COUNT(*) FROM project_tickets "
                    "WHERE workspace_id = 0 AND project_id = :project GROUP BY owner_id"
                ),
                {"project": project},
            ).scalars(),
            reverse=True,
        )


def _owner_lane_plan(engine: Engine, project: bytes) -> dict[str, Any]:
    """MySQL's plan for one owner lane: one owner's tickets in one stage, newest first."""
    with engine.connect() as connection:
        return dict(
            connection.execute(
                sa.text(
                    "EXPLAIN SELECT id FROM project_tickets "
                    "WHERE workspace_id = 0 AND project_id = :project "
                    "AND owner_id = :owner AND stage_id = 'open' "
                    "ORDER BY created_at DESC, id DESC LIMIT 10"
                ),
                {"project": project, "owner": "pat@x"},
            )
            .mappings()
            .one()
        )


def test_the_model_compares_owner_ids_exactly_only_on_mysql() -> None:
    table = SqlProjectTicket.__table__
    mysql_ddl = str(CreateTable(table).compile(dialect=mysql.dialect()))
    assert f"owner_id VARCHAR(256) CHARACTER SET utf8mb4 COLLATE {_EXACT}," in mysql_ddl
    for dialect in (postgresql.dialect(), sqlite.dialect()):
        assert "owner_id VARCHAR(256)," in str(CreateTable(table).compile(dialect=dialect))
    column = table.c.owner_id
    assert column.nullable and column.type.should_evaluate_none
    owner_index = next(index for index in table.indexes if index.name == _INDEX)
    assert [indexed.name for indexed in owner_index.columns] == _INDEX_COLUMNS


def test_upgrade_makes_owner_ids_exact_on_mysql_and_changes_nothing_elsewhere(
    engine: Engine,
) -> None:
    project = uuid4().bytes
    before = _shape(engine)
    if engine.dialect.name != "mysql":
        with _Statements(engine) as statements:
            _migrate_on_one_connection(engine, _REVISION)
        assert statements.ddl == []
        assert _shape(engine) == before
        assert _get_current_db_revision(engine) == _REVISION
        return

    # Before the revision, the table's default collation merges each pair.
    column_collation, table_collation = _collations(engine)
    assert column_collation == table_collation != _EXACT
    _insert_owners(engine, project)
    assert _matches(engine, project, "pat@x") == ["Pat@x", "pat@x"]
    assert _groups(engine, project) == [2, 2, 2]

    with _Statements(engine) as statements:
        _migrate_on_one_connection(engine, _REVISION)
    assert statements.ddl == [_ALTER_EXACT]
    assert _get_current_db_revision(engine) == _REVISION
    assert _collations(engine) == (_EXACT, table_collation)
    owner_id = next(column for column in _columns(engine, _TABLE) if column[0] == "owner_id")
    assert owner_id == ("owner_id", "varchar(256)", "utf8mb4", _EXACT, "YES", None, "")
    # Only the owner column changed, and every row is still there.
    after = _shape(engine)
    assert {**after, "columns": None} == {**before, "columns": None}
    assert [c for c in after["columns"] if c[0] != "owner_id"] == [
        c for c in before["columns"] if c[0] != "owner_id"
    ]
    for owner in _OWNERS:
        assert _matches(engine, project, owner) == [owner]
    assert _groups(engine, project) == [1] * len(_OWNERS)

    # The rebuilt owner index still serves an owner lane.
    indexes = {index["name"]: index for index in sa.inspect(engine).get_indexes(_TABLE)}
    assert indexes[_INDEX]["column_names"] == _INDEX_COLUMNS
    plan = _owner_lane_plan(engine, project)
    assert plan["key"] == _INDEX, plan

    # A lost version stamp makes the upgrade run again, without any DDL.
    _stamp(engine, _PREVIOUS)
    with _Statements(engine) as statements:
        _migrate_on_one_connection(engine, _REVISION)
    assert statements.ddl == []
    assert _get_current_db_revision(engine) == _REVISION
    assert _collations(engine) == (_EXACT, table_collation)


def test_the_migrated_column_matches_the_model_on_mysql(engine: Engine) -> None:
    if engine.dialect.name != "mysql":
        pytest.skip("the collation variant applies only to MySQL")
    _migrate_on_one_connection(engine, _REVISION)
    copy = SqlProjectTicket.__table__.to_metadata(sa.MetaData(), name="project_tickets_from_model")
    # Copies lose the SQLite-only guard on these checks, and MySQL check names are
    # unique per database, so build the copy without them.
    for constraint in list(copy.constraints):
        if isinstance(constraint, sa.CheckConstraint):
            copy.constraints.remove(constraint)
    copy.create(engine)
    try:
        assert _columns(engine, copy.name) == _columns(engine, _TABLE)
    finally:
        copy.drop(engine)


def test_upgrade_succeeds_on_retry_after_a_failure_that_follows_the_alter(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid4().bytes
    _insert_owners(engine, project)
    before = _shape(engine)
    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", _fail_before_stamp)
        with _Statements(engine) as statements, pytest.raises(RuntimeError, match="injected"):
            _migrate_on_one_connection(engine, _REVISION)
    assert _get_current_db_revision(engine) == _PREVIOUS
    if engine.dialect.name == "mysql":
        # MySQL commits DDL at once, so the ALTER stays applied without a stamp.
        assert statements.ddl == [_ALTER_EXACT]
        assert _collations(engine)[0] == _EXACT
    else:
        assert statements.ddl == []
        assert _shape(engine) == before

    with _Statements(engine) as statements:
        _migrate_on_one_connection(engine, _REVISION)
    assert statements.ddl == []
    assert _get_current_db_revision(engine) == _REVISION
    if engine.dialect.name == "mysql":
        assert _collations(engine)[0] == _EXACT
        assert _matches(engine, project, "pat@x") == ["pat@x"]
    else:
        assert _shape(engine) == before


def test_downgrade_restores_the_default_collation_and_succeeds_on_retry(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid4().bytes
    _insert_owners(engine, project)
    before = _shape(engine)
    original_collations = _collations(engine) if engine.dialect.name == "mysql" else None
    _migrate_on_one_connection(engine, _REVISION)

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", _fail_before_stamp)
        with _Statements(engine) as statements, pytest.raises(RuntimeError, match="injected"):
            _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert _get_current_db_revision(engine) == _REVISION
    if engine.dialect.name == "mysql":
        assert statements.ddl == [_ALTER_DEFAULT]
        assert _collations(engine) == original_collations
    else:
        assert statements.ddl == []

    with _Statements(engine) as statements:
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert statements.ddl == []
    assert _get_current_db_revision(engine) == _PREVIOUS
    assert _shape(engine) == before
    if engine.dialect.name == "mysql":
        assert _collations(engine) == original_collations
        assert _matches(engine, project, "pat@x") == ["Pat@x", "pat@x"]
        indexes = {index["name"]: index for index in sa.inspect(engine).get_indexes(_TABLE)}
        assert indexes[_INDEX]["column_names"] == _INDEX_COLUMNS

    # The upgrade works again after a downgrade.
    _migrate_on_one_connection(engine, _REVISION)
    assert _get_current_db_revision(engine) == _REVISION
    if engine.dialect.name == "mysql":
        assert _matches(engine, project, "pat@x") == ["pat@x"]
