"""Stable Factory ticket-number schema (revision 6f11a0d98172)."""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command, op
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversationItem,
    SqlConversationMetadata,
    SqlProject,
    SqlProjectTicket,
    SqlProjectTicketCounter,
    SqlScheduledTask,
    SqlSessionPermission,
    Uuid16,
)
from omnigent.db.utils import _build_alembic_config, clear_engine_cache
from tests._helpers.statements import recorded_statements

_PREVIOUS = "2f989bb985f7"
_REVISION = "6f11a0d98172"
_TICKETS = "project_tickets"
_COUNTERS = "project_ticket_counters"
_INDEX = "uq_project_tickets_number"
_INDEX_COLUMNS = ["workspace_id", "project_id", "number"]
_CONFIGURED_DIALECT = sa.engine.make_url(
    os.environ.get("OMNIGENT_TEST_DB_URI") or "sqlite://"
).get_backend_name()


def _migrate(engine: sa.Engine, step: str, target: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        config.attributes["connection"] = connection
        getattr(command, step)(config, target)
        connection.commit()


@pytest.fixture
def previous_revision_engine(tmp_path: Path) -> Iterator[sa.Engine]:
    """Use a private database so migration tests never rewind a shared database."""
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    admin = sa.create_engine(root_uri, isolation_level="AUTOCOMMIT") if root_uri else None
    database = f"ticket_numbers_{os.getpid()}_{tmp_path.name.replace('-', '_')}"
    uri = f"sqlite:///{tmp_path / 'tickets.db'}"
    engine = None
    try:
        if admin is not None:
            with admin.connect() as connection:
                connection.execute(sa.text(f"CREATE DATABASE {database}"))
            uri = admin.url.set(database=database).render_as_string(hide_password=False)
        engine = sa.create_engine(uri)
        if engine.dialect.name == "cockroachdb":
            metadata = sa.MetaData()
            tickets = SqlProjectTicket.__table__.to_metadata(metadata)
            for constraint in list(tickets.constraints):
                if isinstance(constraint, sa.CheckConstraint):
                    tickets.constraints.remove(constraint)
            tickets.indexes.remove(
                next(index for index in tickets.indexes if index.name == _INDEX)
            )
            tickets.indexes.remove(
                next(
                    index
                    for index in tickets.indexes
                    if index.name == "ix_project_tickets_stage_priority"
                )
            )
            tickets.indexes.remove(
                next(
                    index
                    for index in tickets.indexes
                    if index.name == "ix_project_tickets_ask_open"
                )
            )
            tickets._columns.remove(tickets.c.number)
            tickets._columns.remove(tickets.c.priority)
            tickets._columns.remove(tickets.c.ask_open_at)
            with engine.connect() as connection:
                connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
                metadata.create_all(connection)
                connection.commit()
            _migrate(engine, "stamp", _PREVIOUS)
        else:
            _migrate(engine, "upgrade", _PREVIOUS)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        clear_engine_cache()
        if admin is not None:
            with admin.connect() as connection:
                cascade = " CASCADE" if admin.dialect.name == "cockroachdb" else ""
                connection.execute(sa.text(f"DROP DATABASE IF EXISTS {database}{cascade}"))
            admin.dispose()


def _ticket_values(
    number: int, *, project: bytes = b"p" * 16, ticket: bytes | None = None
) -> dict[str, Any]:
    return {
        "workspace_id": 1,
        "project_id": project,
        "id": ticket or number.to_bytes(16, "big"),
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
    }


def _upgrade_to_head(engine: sa.Engine) -> None:
    if engine.dialect.name == "cockroachdb":
        # Later revisions also inspect these tables; production bootstraps them from metadata.
        metadata = sa.MetaData()
        for model in (
            SqlConversationMetadata,
            SqlScheduledTask,
            SqlProject,
            SqlConversationItem,
            SqlSessionPermission,
        ):
            table = model.__table__.to_metadata(metadata)
            for constraint in list(table.constraints):
                if isinstance(constraint, sa.CheckConstraint):
                    table.constraints.remove(constraint)
        with engine.connect() as connection:
            connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            metadata.create_all(connection)
            connection.commit()
    _migrate(engine, "upgrade", "head")


def _assert_schema(engine: sa.Engine, *, expected_revision: str = _REVISION) -> None:
    inspector = sa.inspect(engine)
    columns = {column["name"]: column for column in inspector.get_columns(_TICKETS)}
    number = columns["number"]
    expected_bigint = "INTEGER" if engine.dialect.name == "cockroachdb" else "BIGINT"
    assert number["type"].compile(dialect=engine.dialect).upper() == expected_bigint
    assert number["nullable"] is True and number["default"] is None
    index = {item["name"]: item for item in inspector.get_indexes(_TICKETS)}[_INDEX]
    assert index["column_names"] == _INDEX_COLUMNS
    assert bool(index["unique"])

    assert inspector.get_table_names().count(_COUNTERS) == 1
    counter_columns = inspector.get_columns(_COUNTERS)
    assert [column["name"] for column in counter_columns] == [
        "workspace_id",
        "project_id",
        "last_number",
    ]
    assert all(not column["nullable"] and column["default"] is None for column in counter_columns)
    model_columns = {column.name: column for column in SqlProjectTicketCounter.__table__.columns}
    for column in counter_columns:
        model_column = model_columns[column["name"]]
        actual_type = column["type"].compile(dialect=engine.dialect).upper()
        expected_type = model_column.type.compile(dialect=engine.dialect).upper()
        if engine.dialect.name == "cockroachdb" and isinstance(model_column.type, sa.BigInteger):
            expected_type = "INTEGER"
        if engine.dialect.name == "cockroachdb" and isinstance(model_column.type, Uuid16):
            expected_type = "BLOB"
        assert actual_type == expected_type
        assert column["nullable"] == model_column.nullable
        assert column["default"] is model_column.server_default is None
    assert inspector.get_pk_constraint(_COUNTERS)["constrained_columns"] == [
        "workspace_id",
        "project_id",
    ]
    assert inspector.get_indexes(_COUNTERS) == []
    assert inspector.get_unique_constraints(_COUNTERS) == []
    assert inspector.get_foreign_keys(_COUNTERS) == []
    assert inspector.get_check_constraints(_COUNTERS) == []
    ticket_checks = {check["name"] for check in inspector.get_check_constraints(_TICKETS)}
    assert not any(name is not None and "number" in name for name in ticket_checks)

    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == expected_revision
        )


def test_upgrade_matches_models_and_enforces_project_scoped_uniqueness(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    tickets = sa.Table(_TICKETS, sa.MetaData(), autoload_with=engine)
    with engine.begin() as connection:
        connection.execute(tickets.insert().values(**_ticket_values(1)))

    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    # Current metadata includes columns added after the number migration.
    _upgrade_to_head(engine)
    inspector = sa.inspect(engine)
    assert [column.name for column in SqlProjectTicket.__table__.columns] == [
        column["name"] for column in inspector.get_columns(_TICKETS)
    ]
    assert [column.name for column in SqlProjectTicketCounter.__table__.columns] == [
        column["name"] for column in inspector.get_columns(_COUNTERS)
    ]

    tickets = sa.Table(_TICKETS, sa.MetaData(), autoload_with=engine)
    counters = sa.Table(_COUNTERS, sa.MetaData(), autoload_with=engine)
    with engine.begin() as connection:
        assert connection.execute(sa.select(tickets.c.number)).scalar_one() is None
        connection.execute(
            tickets.insert(),
            [
                {**_ticket_values(2), "number": None},
                {**_ticket_values(3), "number": None},
                {**_ticket_values(4), "number": 1},
                {**_ticket_values(5, project=b"q" * 16), "number": 1},
                {**_ticket_values(6), "workspace_id": 2, "number": 1},
            ],
        )
        connection.execute(
            counters.insert(),
            [
                {"workspace_id": 1, "project_id": b"p" * 16, "last_number": 1},
                {"workspace_id": 1, "project_id": b"q" * 16, "last_number": 1},
                {"workspace_id": 2, "project_id": b"p" * 16, "last_number": 1},
            ],
        )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(tickets.insert().values(**{**_ticket_values(6), "number": 1}))
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            counters.insert().values(workspace_id=1, project_id=b"p" * 16, last_number=2)
        )


def test_current_writers_omit_number_and_updates_preserve_it(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    _upgrade_to_head(engine)
    ticket_id = "1" * 32
    project_id = "2" * 32
    with recorded_statements(engines=[engine]) as statements:
        with Session(engine) as session:
            session.add(
                SqlProjectTicket(
                    workspace_id=1,
                    project_id=project_id,
                    id=ticket_id,
                    title="title",
                    description="description",
                    stage_id="open",
                    labels=[],
                    related_ids=None,
                    latest_update="",
                    requested_by=None,
                    comment_count=0,
                    next_event_position=0,
                    created_at=1,
                    updated_at=1,
                )
            )
            session.commit()
    inserts = [
        statement for statement in statements if statement.lstrip().upper().startswith("INSERT")
    ]
    assert inserts and all(not re.search(r"\bnumber\b", statement) for statement in inserts)

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "UPDATE project_tickets SET number=7 "
                "WHERE workspace_id=1 AND project_id=:project AND id=:ticket"
            ),
            {"project": bytes.fromhex(project_id), "ticket": bytes.fromhex(ticket_id)},
        )
    with recorded_statements(engines=[engine]) as statements:
        with Session(engine) as session:
            row = session.get(SqlProjectTicket, (1, project_id, ticket_id))
            assert row is not None
            with pytest.raises(sa.exc.InvalidRequestError, match="raiseload"):
                _ = row.number
            row.title = "updated"
            session.commit()
    updates = [
        statement for statement in statements if statement.lstrip().upper().startswith("UPDATE")
    ]
    assert updates and all(not re.search(r"\bnumber\b", statement) for statement in updates)
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT number FROM project_tickets")).scalar_one() == 7


@pytest.mark.parametrize("failure_after", range(1, 5))
def test_upgrade_resumes_after_each_step(
    previous_revision_engine: sa.Engine,
    monkeypatch: pytest.MonkeyPatch,
    failure_after: int,
) -> None:
    engine = previous_revision_engine
    calls = 0

    def interrupt_after(original: Any) -> Any:
        def invoke(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == failure_after:
                raise RuntimeError("injected interruption")
            return result

        return invoke

    with monkeypatch.context() as patch:
        patch.setattr(op, "add_column", interrupt_after(op.add_column))
        patch.setattr(op, "create_index", interrupt_after(op.create_index))
        patch.setattr(op, "create_table", interrupt_after(op.create_table))
        patch.setattr(
            HeadMaintainer, "update_to_step", interrupt_after(HeadMaintainer.update_to_step)
        )
        with pytest.raises(RuntimeError, match="injected interruption"):
            _migrate(engine, "upgrade", _REVISION)
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


@pytest.mark.parametrize("wrong_object", ["column", "index", "non_unique_index", "table"])
def test_upgrade_rejects_an_existing_object_with_the_right_name_and_wrong_shape(
    previous_revision_engine: sa.Engine, wrong_object: str
) -> None:
    engine = previous_revision_engine
    if wrong_object == "table":
        metadata = sa.MetaData()
        sa.Table(
            _COUNTERS,
            metadata,
            sa.Column("workspace_id", sa.BigInteger(), primary_key=True, nullable=False),
            sa.Column("project_id", Uuid16(), primary_key=True, nullable=False),
            sa.Column("last_number", sa.String(32), nullable=False),
        ).create(engine)
    else:
        with engine.begin() as connection:
            if wrong_object == "column":
                connection.execute(sa.text("ALTER TABLE project_tickets ADD COLUMN number TEXT"))
            else:
                connection.execute(sa.text("ALTER TABLE project_tickets ADD COLUMN number BIGINT"))
                columns = (
                    "workspace_id, project_id, number"
                    if wrong_object == "non_unique_index"
                    else "workspace_id, number"
                )
                unique = "" if wrong_object == "non_unique_index" else "UNIQUE "
                connection.execute(
                    sa.text(
                        f"CREATE {unique}INDEX uq_project_tickets_number "
                        f"ON project_tickets ({columns})"
                    )
                )
    with pytest.raises(RuntimeError, match=r"expected|must not"):
        _migrate(engine, "upgrade", _REVISION)


@pytest.mark.parametrize(
    "wrong_object",
    ["partial_index", "generated_number", "generated_counter"],
)
def test_sqlite_upgrade_rejects_non_writable_or_partial_schema(
    tmp_path: Path, wrong_object: str
) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'wrong-shape.db'}")
    try:
        _migrate(engine, "upgrade", _PREVIOUS)
        with engine.begin() as connection:
            if wrong_object == "partial_index":
                connection.execute(sa.text("ALTER TABLE project_tickets ADD COLUMN number BIGINT"))
                connection.execute(
                    sa.text(
                        "CREATE UNIQUE INDEX uq_project_tickets_number "
                        "ON project_tickets (workspace_id, project_id, number) WHERE number < 0"
                    )
                )
            elif wrong_object == "generated_number":
                connection.execute(
                    sa.text(
                        "ALTER TABLE project_tickets ADD COLUMN number BIGINT "
                        "GENERATED ALWAYS AS (workspace_id) VIRTUAL"
                    )
                )
            else:
                connection.execute(
                    sa.text(
                        "CREATE TABLE project_ticket_counters ("
                        "workspace_id BIGINT NOT NULL, project_id BLOB NOT NULL, "
                        "last_number BIGINT GENERATED ALWAYS AS (workspace_id) STORED NOT NULL, "
                        "PRIMARY KEY (workspace_id, project_id))"
                    )
                )
        with pytest.raises(RuntimeError, match=r"definition|writable"):
            _migrate(engine, "upgrade", _REVISION)
    finally:
        engine.dispose()


def test_downgrade_retains_additive_schema_and_data(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    tickets = sa.Table(_TICKETS, sa.MetaData(), autoload_with=engine)
    with engine.begin() as connection:
        connection.execute(tickets.insert().values(**_ticket_values(1)))
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    _migrate(engine, "downgrade", _PREVIOUS)
    _assert_schema(engine, expected_revision=_PREVIOUS)
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM project_tickets")).scalar_one() == 1
        )
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


@pytest.mark.parametrize("allocated_state", ["ticket", "counter"])
def test_downgrade_retains_allocated_numbers(
    previous_revision_engine: sa.Engine, allocated_state: str
) -> None:
    engine = previous_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    with engine.begin() as connection:
        if allocated_state == "ticket":
            tickets = sa.Table(_TICKETS, sa.MetaData(), autoload_with=connection)
            connection.execute(tickets.insert().values(**{**_ticket_values(1), "number": 1}))
        else:
            connection.execute(
                sa.text(
                    "INSERT INTO project_ticket_counters "
                    "(workspace_id, project_id, last_number) VALUES (1, :project, 1)"
                ),
                {"project": b"p" * 16},
            )
    _migrate(engine, "downgrade", _PREVIOUS)
    _assert_schema(engine, expected_revision=_PREVIOUS)
    with engine.connect() as connection:
        if allocated_state == "ticket":
            assert (
                connection.execute(sa.text("SELECT number FROM project_tickets")).scalar_one() == 1
            )
        else:
            assert (
                connection.execute(
                    sa.text("SELECT last_number FROM project_ticket_counters")
                ).scalar_one()
                == 1
            )
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


@pytest.fixture(params=["sqlite", "cloudflare_d1+local_sqlite"])
def autocommitting_revision_engine(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[sa.Engine]:
    importlib.import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "autocommit.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _PREVIOUS)
    engine = sa.create_engine(f"{request.param}:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_autocommitting_downgrade_preserves_schema_and_rows_across_interruption(
    autocommitting_revision_engine: sa.Engine, event: str
) -> None:
    engine = autocommitting_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    tickets = sa.Table(_TICKETS, sa.MetaData(), autoload_with=engine)
    with engine.connect() as connection:
        connection.execute(tickets.insert().values(**_ticket_values(1)))

    def interrupt(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if statement.upper().startswith("UPDATE ALEMBIC_VERSION"):
            raise RuntimeError("injected version-stamp interruption")

    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement.upper())

    sa.event.listen(engine, "before_cursor_execute", record)
    sa.event.listen(engine, event, interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected version-stamp interruption"):
            _migrate(engine, "downgrade", _PREVIOUS)
    finally:
        sa.event.remove(engine, event, interrupt)
        sa.event.remove(engine, "before_cursor_execute", record)

    assert any("ALEMBIC_VERSION" in statement for statement in statements)
    assert not any(
        table.upper() in statement for table in (_TICKETS, _COUNTERS) for statement in statements
    )
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    expected_revision = _REVISION if event == "before_cursor_execute" else _PREVIOUS
    _assert_schema(engine, expected_revision=expected_revision)
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM project_tickets")).scalar_one() == 1
        )
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


def test_postgres_catalog_query_supports_versions_before_15() -> None:
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.6f11a0d98172_add_project_ticket_number_schema"
    )
    assert migration._postgres_nulls_not_distinct_expression((14, 12)) == "false"
    assert migration._postgres_nulls_not_distinct_expression((15, 0)) == ("i.indnullsnotdistinct")


def test_number_index_allows_benign_reflected_dialect_defaults() -> None:
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.6f11a0d98172_add_project_ticket_number_schema"
    )
    migration._validate_number_index(
        {
            "column_names": _INDEX_COLUMNS,
            "unique": True,
            "dialect_options": {
                "postgresql_include": [],
                "postgresql_nulls_not_distinct": False,
                "postgresql_using": "btree",
                "postgresql_where": None,
                "postgresql_with": {},
            },
            "include_columns": [],
        },
        dialect_name=None,
    )
    reflected_crdb = {
        "column_names": _INDEX_COLUMNS,
        "unique": True,
        "column_sorting": dict.fromkeys(_INDEX_COLUMNS, ("nulls_first",)),
        "dialect_options": {
            "postgresql_ops": dict.fromkeys(_INDEX_COLUMNS),
            "postgresql_using": "prefix",
        },
        "include_columns": [],
    }
    with pytest.raises(RuntimeError, match="definition"):
        migration._validate_number_index(reflected_crdb, dialect_name=None)
    migration._validate_number_index(reflected_crdb, dialect_name="cockroachdb")
    with pytest.raises(RuntimeError, match="definition"):
        migration._validate_number_index(
            {
                **reflected_crdb,
                "dialect_options": {
                    **reflected_crdb["dialect_options"],
                    "postgresql_using": "gin",
                },
            },
            dialect_name="cockroachdb",
        )
    with pytest.raises(RuntimeError, match="definition"):
        migration._validate_number_index(
            {
                **reflected_crdb,
                "column_sorting": {
                    **reflected_crdb["column_sorting"],
                    "number": ("desc", "nulls_last"),
                },
            },
            dialect_name="cockroachdb",
        )


def test_postgres_rebuilds_an_invalid_interrupted_unique_index(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    if _CONFIGURED_DIALECT != "postgresql":
        pytest.skip("requires PostgreSQL")
    with engine.begin() as connection:
        connection.execute(sa.text("ALTER TABLE project_tickets ADD COLUMN number BIGINT"))
        tickets = sa.Table(_TICKETS, sa.MetaData(), autoload_with=connection)
        connection.execute(
            tickets.insert(),
            [
                {**_ticket_values(1), "number": 1},
                {**_ticket_values(2), "number": 1},
            ],
        )
    with (
        pytest.raises(IntegrityError),
        engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection,
    ):
        connection.execute(
            sa.text(
                "CREATE UNIQUE INDEX CONCURRENTLY uq_project_tickets_number "
                "ON project_tickets (workspace_id, project_id, number)"
            )
        )
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = 'uq_project_tickets_number'::regclass"
                )
            ).scalar_one()
            is False
        )
    with engine.begin() as connection:
        connection.execute(
            sa.text("DELETE FROM project_tickets WHERE id=:ticket"),
            {"ticket": (2).to_bytes(16, "big")},
        )
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = 'uq_project_tickets_number'::regclass"
                )
            ).scalar_one()
            is True
        )


@pytest.mark.parametrize("wrong_semantics", ["partial", "nulls_not_distinct", "included"])
def test_postgres_rejects_a_named_index_with_wrong_semantics(
    previous_revision_engine: sa.Engine, wrong_semantics: str
) -> None:
    engine = previous_revision_engine
    if _CONFIGURED_DIALECT != "postgresql":
        pytest.skip("requires PostgreSQL")
    if wrong_semantics == "nulls_not_distinct" and (engine.dialect.server_version_info or ()) < (
        15,
    ):
        pytest.skip("NULLS NOT DISTINCT requires PostgreSQL 15")
    suffix = {
        "partial": " WHERE number IS NOT NULL",
        "nulls_not_distinct": " NULLS NOT DISTINCT",
        "included": " INCLUDE (id)",
    }[wrong_semantics]
    with engine.begin() as connection:
        connection.execute(sa.text("ALTER TABLE project_tickets ADD COLUMN number BIGINT"))
        connection.execute(
            sa.text(
                "CREATE UNIQUE INDEX uq_project_tickets_number "
                "ON project_tickets (workspace_id, project_id, number)" + suffix
            )
        )
    with pytest.raises(RuntimeError, match="PostgreSQL semantics"):
        _migrate(engine, "upgrade", _REVISION)
