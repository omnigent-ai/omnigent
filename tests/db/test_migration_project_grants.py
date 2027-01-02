"""Shared grant schema keys and empty-database migration/bootstrap parity."""

from __future__ import annotations

import importlib
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from omnigent.db.db_models import SqlProjectGrant, SqlProjectGrantEvent
from omnigent.db.utils import _build_alembic_config
from tests.db.test_migration_beta_events_purge_index import engine as engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "9c27d4e8b6a1"
_REVISION = "7f6a93c2d810"
_MODELS = (SqlProjectGrant, SqlProjectGrantEvent)
_PRIMARY_KEYS = {
    "project_grants": ["workspace_id", "project_id", "grant_id_digest"],
    "project_grant_events": [
        "workspace_id",
        "project_id",
        "grant_id_digest",
        "operation_id_digest",
    ],
}
_SEQUENCE_INDEX = (
    "uq_project_grant_events_sequence",
    ("workspace_id", "project_id", "grant_id_digest", "sequence"),
    True,
)
_COLUMNS = {
    "project_grants": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("grant_id_digest", "BINARY(32)", False),
        ("grant_kind", "SMALLINT", False),
        ("revision", "BIGINT", False),
        ("status", "SMALLINT", False),
        ("generation", "BIGINT", False),
        ("pending_operation_id_digest", "BINARY(32)", True),
        ("payload", "VARBINARY(16383)", False),
    ],
    "project_grant_events": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("grant_id_digest", "BINARY(32)", False),
        ("operation_id_digest", "BINARY(32)", False),
        ("sequence", "BIGINT", False),
        ("payload", "VARBINARY(16383)", False),
    ],
}
_ROWS = {
    "project_grants": {
        "workspace_id": 1,
        "project_id": b"p" * 16,
        "grant_id_digest": b"g" * 32,
        "grant_kind": 1,
        "revision": 1,
        "status": 1,
        "generation": 1,
        "pending_operation_id_digest": None,
        "payload": b"x" * 16_383,
    },
    "project_grant_events": {
        "workspace_id": 1,
        "project_id": b"p" * 16,
        "grant_id_digest": b"g" * 32,
        "operation_id_digest": b"o" * 32,
        "sequence": 1,
        "payload": b"x" * 16_383,
    },
}


def _schema(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    return {
        table: {
            "columns": [
                (column["name"], str(column["type"]), column["nullable"], column["default"])
                for column in inspector.get_columns(table)
            ],
            "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
            "indexes": sorted(
                (index["name"], tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table)
            ),
            "foreign_keys": inspector.get_foreign_keys(table),
            "checks": sorted(
                (check["name"], " ".join(check["sqltext"].split()))
                for check in inspector.get_check_constraints(table)
            ),
        }
        for table in inspector.get_table_names()
    }


def test_empty_database_upgrade_downgrade_and_bootstrap_schema(tmp_path: Path) -> None:
    """The chain and bootstrap agree; downgrade only undoes empty grant tables."""
    uri = f"sqlite:///{tmp_path / 'grants.db'}"
    engine = sa.create_engine(uri)
    bootstrap = sa.create_engine(f"sqlite:///{tmp_path / 'bootstrap.db'}")
    config = _build_alembic_config(uri)

    def migrate(target: str, *, downgrade: bool = False) -> None:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            (command.downgrade if downgrade else command.upgrade)(config, target)

    try:
        migrate(_PREVIOUS)
        before = _schema(engine)
        migrate(_REVISION)
        after = _schema(engine)
        assert set(after) - set(before) == set(_PRIMARY_KEYS)
        assert {name: shape for name, shape in after.items() if name in before} == before
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _REVISION
            )

        for model in _MODELS:
            model.__table__.create(bootstrap)
        assert _schema(bootstrap) == {name: after[name] for name in _PRIMARY_KEYS}
        for table, primary_key in _PRIMARY_KEYS.items():
            shape = after[table]
            assert shape["primary_key"] == primary_key
            assert shape["indexes"] == (
                [_SEQUENCE_INDEX] if table == "project_grant_events" else []
            )
            assert shape["foreign_keys"] == []
            assert [(name, nullable) for name, _, nullable, _ in shape["columns"]] == [
                (name, nullable) for name, _, nullable in _COLUMNS[table]
            ]
            assert all(default is None for _, _, _, default in shape["columns"])

        migrate(_PREVIOUS, downgrade=True)
        assert _schema(engine) == before
        # A committed first table can precede an interrupted upgrade.
        SqlProjectGrant.__table__.create(engine)
        grants = sa.Table("project_grants", sa.MetaData(), autoload_with=engine)
        grant_row = _ROWS["project_grants"]
        with engine.begin() as connection:
            connection.execute(grants.insert(), grant_row)
        migrate(_REVISION)
        assert _schema(engine) == after
        # A grant without events must still protect the events table and its index.
        with pytest.raises(RuntimeError, match="Grant tables must be empty before downgrade"):
            migrate(_PREVIOUS, downgrade=True)
        assert _schema(engine) == after
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row

        events = sa.Table("project_grant_events", sa.MetaData(), autoload_with=engine)
        event_row = _ROWS["project_grant_events"]
        with engine.begin() as connection:
            connection.execute(events.insert(), event_row)
        for override in ({"sequence": 2}, {"operation_id_digest": b"n" * 32}):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(events.insert(), event_row | override)
        for table, row, distinct in (
            (grants, grant_row, {"grant_id_digest": b"h" * 32}),
            (events, event_row, {"operation_id_digest": b"n" * 32, "sequence": 2}),
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(table.insert(), row | distinct | {"payload": b"x" * 16_384})

        sequence_index = next(
            index for index in events.indexes if index.name == _SEQUENCE_INDEX[0]
        )
        sequence_index.drop(engine)
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PREVIOUS},
            )
        migrate(_REVISION)
        assert _schema(engine) == after
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row
            assert connection.execute(sa.select(events)).mappings().one() == event_row
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _REVISION
            )

        sequence_index.drop(engine)
        conflicting_index = sa.Index(
            _SEQUENCE_INDEX[0],
            *(events.c[name] for name in _SEQUENCE_INDEX[1]),
            unique=True,
            sqlite_where=sa.text("sequence > 1"),
        )
        conflicting_index.create(engine)
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PREVIOUS},
            )
        conflicting = _schema(engine)
        with pytest.raises(
            RuntimeError, match="uq_project_grant_events_sequence has a conflicting definition"
        ):
            migrate(_REVISION)
        assert _schema(engine) == conflicting
        conflicting_index.drop(engine)
        sequence_index.create(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE project_grants ADD COLUMN unexpected INTEGER")
        conflicting = _schema(engine)
        with pytest.raises(RuntimeError, match="project_grants has conflicting columns"):
            migrate(_REVISION)
        assert _schema(engine) == conflicting
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row
            assert connection.execute(sa.select(events)).mappings().one() == event_row

    finally:
        bootstrap.dispose()
        engine.dispose()


def test_sqlite_digest_storage(tmp_path: Path) -> None:
    """Raw SQL must store every digest as 32 bytes, with only pending nullable."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'digests.db'}")
    try:
        migration = importlib.import_module(
            "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
        )
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
        for table, row in _ROWS.items():
            insert = sa.text(
                f"INSERT INTO {table} ({', '.join(row)}) "
                f"VALUES ({', '.join(':' + column for column in row)})"
            )
            with engine.connect() as connection:
                for column in (name for name in row if name.endswith("_digest")):
                    for value in (
                        b"d" * 32,
                        None,
                        "d" * 32,
                        "d" * 32 + "\0" + "x" * 20_000,
                        b"d" * 31,
                        b"d" * 33,
                    ):
                        try:
                            if value == b"d" * 32 or (
                                value is None and column == "pending_operation_id_digest"
                            ):
                                connection.execute(insert, row | {column: value})
                            else:
                                with pytest.raises(sa.exc.IntegrityError):
                                    connection.execute(insert, row | {column: value})
                        finally:
                            connection.rollback()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("table_name", "conflict"),
    [
        ("project_grants", "check"),
        ("project_grants", "unique"),
        ("project_grant_events", "unique"),
        ("project_grant_events", "missing-sequence"),
        ("project_grants", "expression-unique"),
    ],
)
def test_replay_refuses_conflicting_checks_and_unique_indexes(
    tmp_path: Path, table_name: str, conflict: str
) -> None:
    """Refuse real conflicting SQLite schemas without changing their rows or DDL."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'conflicting.db'}")
    metadata = sa.MetaData()
    for model in _MODELS:
        model.__table__.to_metadata(metadata)
    rows = {name: dict(row) for name, row in _ROWS.items()}
    if conflict == "check":
        check = next(
            constraint
            for constraint in metadata.tables[table_name].constraints
            if isinstance(constraint, sa.CheckConstraint)
            and constraint.name == "ck_project_grants_grant_id_digest"
        )
        check.sqltext = sa.text("length(grant_id_digest = 32)")
        rows[table_name]["grant_id_digest"] = b"g" * 20_000
    try:
        metadata.create_all(engine)
        tables = {name: sa.Table(name, sa.MetaData(), autoload_with=engine) for name in rows}
        schema_query = sa.text("SELECT name, type, sql FROM sqlite_master ORDER BY name")
        with engine.begin() as connection:
            for name, table in tables.items():
                connection.execute(table.insert(), rows[name])
            if conflict == "missing-sequence":
                connection.exec_driver_sql(f"DROP INDEX {_SEQUENCE_INDEX[0]}")
            if conflict != "check":
                workspace = (
                    "workspace_id + 0" if conflict == "expression-unique" else "workspace_id"
                )
                connection.exec_driver_sql(
                    f"CREATE UNIQUE INDEX unexpected_unique ON {table_name} "
                    f"({workspace}, project_id)"
                )
            before = connection.execute(schema_query).all()
        with pytest.raises(
            RuntimeError, match=r"conflicting constraints|unexpected unique indexes"
        ):
            with engine.begin() as connection:
                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()
        with engine.connect() as connection:
            assert connection.execute(schema_query).all() == before
            for name, table in tables.items():
                assert connection.execute(sa.select(table)).mappings().one() == rows[name]
    finally:
        engine.dispose()


def test_replay_preserves_rows_on_configured_backend(db_uri: str, engine: sa.Engine) -> None:
    """The isolated db_uri fixture exercises actual backend reflection on replay."""
    tables = [sa.Table(name, sa.MetaData(), autoload_with=engine) for name in _ROWS]
    with engine.begin() as connection:
        original_revision = connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
        for table in tables:
            connection.execute(table.insert(), _ROWS[table.name])
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :revision"),
            {"revision": _PREVIOUS},
        )
    try:
        _migrate_on_one_connection(engine, "head")
        with engine.connect() as connection:
            for table in tables:
                assert connection.execute(sa.select(table)).mappings().one() == _ROWS[table.name]
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == original_revision
            )
    finally:
        # Only the stamp was rewound; keep the shared fixture usable after a failure.
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": original_revision},
            )


def test_native_digest_check_spellings_preserve_structure() -> None:
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    simple = "length(grant_id_digest) = 32"
    pending = "pending_operation_id_digest IS NULL OR length(pending_operation_id_digest) = 32"
    for reflected, expected in (
        ('((length("grant_id_digest") = 32))', simple),
        (
            "((`pending_operation_id_digest` IS NULL) OR "
            "(length(`pending_operation_id_digest`) = 32))",
            pending,
        ),
        ("(octet_length(grant_id_digest) = 32:::INT8)", simple),
        (
            "((pending_operation_id_digest IS NULL) OR "
            "(octet_length(pending_operation_id_digest) = 32::integer))",
            pending,
        ),
    ):
        assert migration._check_sql(reflected) == migration._check_sql(expected)
    assert migration._check_sql("length(grant_id_digest = 32)") != migration._check_sql(simple)
    assert migration._check_sql('"length(grant_id_digest)=32"') != migration._check_sql(simple)


def test_cockroach_catalog_consumes_rows_and_checks_integer_widths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use a real SQLAlchemy result for the simulated CockroachDB type catalog."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'catalog.db'}")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE project_grants "
                "(workspace_id BIGINT PRIMARY KEY NOT NULL, grant_kind SMALLINT NOT NULL)"
            )
            connection.exec_driver_sql("INSERT INTO project_grants VALUES (1, 1)")
            connection.commit()
            context = MigrationContext.configure(connection)
            execute = connection.execute
            grant_kind_type = "smallint"

            def execute_catalog(statement, parameters):
                assert "FROM information_schema.columns" in str(statement)
                assert parameters == {"table": "project_grants"}
                return execute(
                    sa.text(
                        "SELECT 'workspace_id' AS column_name, 'bigint' AS data_type "
                        "UNION ALL SELECT 'grant_kind', :kind"
                    ),
                    {"kind": grant_kind_type},
                )

            def replay() -> None:
                with Operations.context(context):
                    migration._create_table(
                        "project_grants",
                        sa.Column("workspace_id", sa.BigInteger(), primary_key=True),
                        sa.Column("grant_kind", sa.SmallInteger(), nullable=False),
                    )

            with monkeypatch.context() as patch:
                patch.setattr(engine.dialect, "name", "cockroachdb")
                patch.setattr(connection, "execute", execute_catalog)
                replay()
                grant_kind_type = "bigint"
                with pytest.raises(RuntimeError, match=r"project_grants.grant_kind.*conflicting"):
                    replay()
            assert connection.execute(sa.text("SELECT * FROM project_grants")).all() == [(1, 1)]
    finally:
        engine.dispose()


def test_offline_downgrade_requires_live_connection() -> None:
    config = _build_alembic_config("postgresql://")
    config.output_buffer = StringIO()
    with pytest.raises(RuntimeError, match="Downgrade requires a live connection"):
        command.downgrade(config, f"{_REVISION}:{_PREVIOUS}", sql=True)
    assert "SELECT" not in config.output_buffer.getvalue()
    assert "DROP" not in config.output_buffer.getvalue()


def test_replay_accepts_only_the_sequence_index_unique_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MySQL reports a UNIQUE index through both index and constraint reflection."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'reflection.db'}")
    for model in _MODELS:
        model.__table__.create(engine)
    before = _schema(engine)
    own_constraint = {
        "name": _SEQUENCE_INDEX[0],
        "column_names": list(_SEQUENCE_INDEX[1]),
        "duplicates_index": _SEQUENCE_INDEX[0],
    }
    reflected = {"project_grant_events": [own_constraint]}
    get_unique_constraints = engine.dialect.get_unique_constraints

    def reflect_unique(connection, table_name, schema=None, **kwargs):
        if table_name in reflected:
            return reflected[table_name]
        return get_unique_constraints(connection, table_name, schema=schema, **kwargs)

    def replay() -> None:
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

    try:
        monkeypatch.setattr(engine.dialect, "get_unique_constraints", reflect_unique)
        replay()
        assert _schema(engine) == before
        for constraints in (
            [own_constraint | {"column_names": list(reversed(_SEQUENCE_INDEX[1]))}],
            [own_constraint, {"name": "unrelated", "column_names": ["sequence"]}],
        ):
            reflected["project_grant_events"] = constraints
            with pytest.raises(
                RuntimeError, match="project_grant_events has conflicting constraints"
            ):
                replay()
            assert _schema(engine) == before
        reflected["project_grant_events"] = [own_constraint]
        reflected["project_grants"] = [
            own_constraint | {"column_names": _PRIMARY_KEYS["project_grants"]}
        ]
        with pytest.raises(RuntimeError, match="project_grants has conflicting constraints"):
            replay()
        assert _schema(engine) == before

        reflected.clear()
        get_check_constraints = engine.dialect.get_check_constraints

        def reflect_checks(connection, table_name, schema=None, **kwargs):
            return [
                check
                for check in get_check_constraints(connection, table_name, schema=schema, **kwargs)
                if check["name"] != "ck_project_grants_grant_id_digest_blob"
            ]

        with monkeypatch.context() as patch:
            patch.setattr(engine.dialect, "get_check_constraints", reflect_checks)
            with pytest.raises(RuntimeError, match="project_grants has conflicting constraints"):
                replay()
        assert _schema(engine) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "dialect",
    [mysql.dialect(), postgresql.dialect()],
    ids=["mysql", "postgresql"],
)
def test_portable_migration_ddl_matches_bootstrap(dialect: sa.Dialect) -> None:
    """Digest keys are fixed BINARY(32) on MySQL, payloads bounded VARBINARY."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    expected = []
    for model in _MODELS:
        table = model.__table__
        expected.append(str(CreateTable(table).compile(dialect=dialect)).strip() + ";")
        expected.extend(
            str(CreateIndex(index).compile(dialect=dialect)) + ";" for index in table.indexes
        )
        assert [
            (column.name, column.type.compile(dialect=mysql.dialect()), column.nullable)
            for column in table.columns
        ] == _COLUMNS[table.name]
    assert " ".join(output.getvalue().split()) == " ".join(" ".join(expected).split())
