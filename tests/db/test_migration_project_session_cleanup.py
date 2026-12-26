"""Project cleanup intent migration matches the model and advances its ledger."""

from importlib import import_module
from io import StringIO
from pathlib import Path
from typing import cast

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlHost, SqlProjectSessionCleanupIntent
from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_TABLE = "project_session_cleanup_intents"
_DOWN_REVISION = "4ba762d9ce13"
_REVISION = "f8b7d6a5c4e3"
_HOST_REVISION = "ce62b7af4801"
_GENERATION = "project_session_cleanup_generation"
_INDEXES = (
    "ix_project_session_cleanup_host_available",
    "ix_project_session_cleanup_host_created",
)
_COLUMN_COMMENTS = {
    "owner_user_id": "NULL when the project has no account owner.",
    "created_at": "Unix epoch seconds when cleanup was requested.",
    "available_at": "Unix epoch seconds when the intent may next be claimed.",
    "lease_token": "NULL when no worker holds the intent lease.",
}


def test_project_cleanup_intent_migration_matches_model_and_records_ledger(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'project-cleanup-intents.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _DOWN_REVISION)
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
            _DOWN_REVISION
        )
    assert _TABLE not in sa.inspect(engine).get_table_names()

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, _REVISION)
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _REVISION

    engine.dispose()
    inspector = sa.inspect(engine)
    model = cast(sa.Table, SqlProjectSessionCleanupIntent.__table__)
    migrated_columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    assert set(migrated_columns) == set(model.columns.keys())
    for name, model_column in model.columns.items():
        migrated_column = migrated_columns[name]
        assert migrated_column["nullable"] is model_column.nullable
        assert migrated_column["default"] is None
        assert migrated_column["type"].compile(
            dialect=engine.dialect
        ) == model_column.type.compile(dialect=engine.dialect)

    migrated_indexes = {
        index["name"]: index["column_names"] for index in inspector.get_indexes(_TABLE)
    }
    model_indexes = {
        index.name: [column.name for column in index.columns] for index in model.indexes
    }
    assert migrated_indexes == model_indexes
    migrated_checks = {check["sqltext"] for check in inspector.get_check_constraints(_TABLE)}
    model_checks = {
        str(constraint.sqltext)
        for constraint in model.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert migrated_checks == model_checks
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == [
        "workspace_id",
        "project_id",
        "host_id",
        "session_id",
    ]
    assert {name: model.columns[name].comment for name in _COLUMN_COMMENTS} == _COLUMN_COMMENTS
    assert model.columns["workspace_id"].server_default is None
    assert model.columns["available_at"].server_default is None

    migration = import_module(
        "omnigent.db.migrations.versions.f8b7d6a5c4e3_add_project_session_cleanup_intents"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect=mysql.dialect(), opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    migration_sql = output.getvalue()
    for comment in _COLUMN_COMMENTS.values():
        assert comment in migration_sql
    assert "DEFAULT 0" not in migration_sql

    row = {
        "workspace_id": 0,
        "project_id": "1" * 32,
        "host_id": "2" * 32,
        "session_id": "3" * 32,
        "owner_user_id": None,
        "created_at": 1,
        "available_at": 1,
        "lease_token": None,
    }
    with engine.begin() as connection:
        connection.execute(model.insert().values(**row))
        with pytest.raises(IntegrityError):
            connection.execute(
                model.insert().values(
                    **{
                        **row,
                        "project_id": "4" * 32,
                        "lease_token": "x" * 129,
                    }
                )
            )

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _DOWN_REVISION)
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
            _DOWN_REVISION
        )
    assert _TABLE not in sa.inspect(engine).get_table_names()


def test_host_cleanup_signal_preserves_existing_hosts_and_round_trips(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'host-cleanup.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    host_id = "a" * 32
    generation = "b" * 32
    hosts = cast(sa.Table, SqlHost.__table__)
    host = (hosts.c.workspace_id == 0) & (hosts.c.host_id == host_id)

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _REVISION)
        assert _GENERATION not in {c["name"] for c in sa.inspect(connection).get_columns("hosts")}
        connection.execute(
            hosts.insert().values(
                workspace_id=0,
                host_id=host_id,
                user_id="owner",
                name="local",
                status=1,
                created_at=1,
                updated_at=2,
            )
        )
        command.upgrade(config, _HOST_REVISION)
        assert (
            connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _HOST_REVISION
        )
        assert connection.execute(sa.select(hosts.c[_GENERATION]).where(host)).one() == (None,)
        connection.execute(hosts.update().where(host).values({_GENERATION: generation}))
        assert connection.scalar(sa.select(hosts.c[_GENERATION]).where(host)) == generation
        with pytest.raises(IntegrityError):
            connection.execute(
                sa.text("UPDATE hosts SET project_session_cleanup_generation = x'FF'")
            )
        command.downgrade(config, _REVISION)
        assert _GENERATION not in {c["name"] for c in sa.inspect(connection).get_columns("hosts")}
        assert connection.execute(
            sa.select(hosts.c.name, hosts.c.updated_at).where(host)
        ).one() == ("local", 2)


@pytest.mark.parametrize(
    "missing_index", [None, *_INDEXES], ids=["complete", "available", "created"]
)
def test_replayed_upgrade_preserves_rows_and_repairs_indexes(
    db_uri: str, missing_index: str | None
) -> None:
    engine = get_or_create_engine(db_uri)
    hosts = cast(sa.Table, SqlHost.__table__)
    intents = cast(sa.Table, SqlProjectSessionCleanupIntent.__table__)
    host_id = "a" * 32
    generation = "b" * 32
    row = {
        "workspace_id": 0,
        "project_id": "c" * 32,
        "host_id": host_id,
        "session_id": "d" * 32,
        "owner_user_id": "owner@example.test",
        "created_at": 101,
        "available_at": 202,
        "lease_token": "lease",
    }
    with engine.begin() as connection:
        connection.execute(
            hosts.insert().values(
                workspace_id=0,
                host_id=host_id,
                user_id="owner@example.test",
                name="host",
                status=1,
                created_at=1,
                updated_at=2,
                **{_GENERATION: generation},
            )
        )
        connection.execute(intents.insert().values(**row))
    try:
        if missing_index is not None:
            index = next(index for index in intents.indexes if index.name == missing_index)
            with engine.begin() as connection:
                connection.execute(sa.schema.DropIndex(index))
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _DOWN_REVISION},
            )
        _migrate_on_one_connection(engine, _HOST_REVISION)
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == _HOST_REVISION
            )
            assert dict(connection.execute(sa.select(intents)).one()._mapping) == row
            assert connection.scalar(sa.select(hosts.c[_GENERATION])) == generation
        indexes = {
            item["name"]: item["column_names"] for item in sa.inspect(engine).get_indexes(_TABLE)
        }
        assert indexes == {
            index.name: [column.name for column in index.columns] for index in intents.indexes
        }
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _DOWN_REVISION},
            )
        _migrate_on_one_connection(engine, "head")


@pytest.mark.parametrize("state", ["absent", "missing-index"])
def test_replayed_downgrade_accepts_partial_schema(db_uri: str, state: str) -> None:
    engine = get_or_create_engine(db_uri)
    hosts = cast(sa.Table, SqlHost.__table__)
    with engine.begin() as connection:
        connection.execute(
            hosts.insert().values(
                workspace_id=0,
                host_id="a" * 32,
                user_id="owner@example.test",
                name="kept",
                status=1,
                created_at=1,
                updated_at=2,
            )
        )
    try:
        if state == "absent":
            _migrate_on_one_connection(engine, _DOWN_REVISION, downgrade=True)
            with engine.begin() as connection:
                connection.execute(
                    sa.text("UPDATE alembic_version SET version_num = :revision"),
                    {"revision": _HOST_REVISION},
                )
        else:
            table = cast(sa.Table, SqlProjectSessionCleanupIntent.__table__)
            index = next(index for index in table.indexes if index.name == _INDEXES[0])
            with engine.begin() as connection:
                connection.execute(sa.schema.DropIndex(index))
        _migrate_on_one_connection(engine, _DOWN_REVISION, downgrade=True)
        inspector = sa.inspect(engine)
        assert not inspector.has_table(_TABLE)
        assert _GENERATION not in {column["name"] for column in inspector.get_columns("hosts")}
        with engine.connect() as connection:
            assert connection.scalar(sa.select(hosts.c.name)) == "kept"
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == _DOWN_REVISION
            )
    finally:
        _migrate_on_one_connection(engine, "head")


@pytest.mark.parametrize(
    "dialect", [mysql.dialect(), postgresql.dialect()], ids=["mysql", "postgresql"]
)
def test_host_cleanup_signal_uses_native_ddl(dialect: sa.engine.Dialect) -> None:
    migration = import_module(
        "omnigent.db.migrations.versions.ce62b7af4801_signal_project_session_cleanup_on_hosts"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    column = SqlHost.__table__.c[_GENERATION]
    assert f"{_GENERATION} {column.type.compile(dialect=dialect)}" in output.getvalue()
    assert column.comment and column.comment in output.getvalue()
    assert column.nullable and "NOT NULL" not in output.getvalue()
    assert "AS BLOB" not in output.getvalue()
    assert "AS BLOB" not in str(
        sa.schema.CreateTable(cast(sa.Table, SqlHost.__table__)).compile(dialect=dialect)
    )


@pytest.mark.parametrize("dialect_name", ["mysql", "postgresql", "cockroachdb"])
def test_cleanup_migrations_compile_offline_in_both_directions(dialect_name: str) -> None:
    if dialect_name == "cockroachdb":
        pytest.importorskip("sqlalchemy_cockroachdb")
    dialect = sa.create_mock_engine(f"{dialect_name}://", lambda *_a, **_kw: None).dialect
    table_migration = import_module(
        "omnigent.db.migrations.versions.f8b7d6a5c4e3_add_project_session_cleanup_intents"
    )
    host_migration = import_module(
        "omnigent.db.migrations.versions.ce62b7af4801_signal_project_session_cleanup_on_hosts"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        table_migration.upgrade()
        host_migration.upgrade()
        host_migration.downgrade()
        table_migration.downgrade()
    sql = output.getvalue()
    assert f"CREATE TABLE {_TABLE}" in sql
    assert all(name in sql for name in _INDEXES)
    assert f"DROP TABLE {_TABLE}" in sql
    assert f"ADD COLUMN {_GENERATION}" in sql
    assert f"DROP COLUMN {_GENERATION}" in sql
