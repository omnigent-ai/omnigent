"""Additive identity agent storage and recovery after an unstamped schema change."""

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.dialects import mysql, postgresql, sqlite

from omnigent.db.db_models import SqlProjectIdentity, Uuid16
from omnigent.db.utils import get_or_create_engine
from tests.db.test_migration_beta_events_purge_index import _current_revisions
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "130b0e8d0e13"
_REVISION = "84d572255c16"
_TABLE = "project_identities"


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    database = get_or_create_engine(db_uri)
    yield database
    _migrate_on_one_connection(database, "head")


def test_model_agent_reference_is_plain_nullable_uuid() -> None:
    column = SqlProjectIdentity.__table__.c.agent_id
    assert isinstance(column.type, Uuid16)
    assert column.nullable and not column.index and not column.foreign_keys
    assert column.default is None and column.server_default is None
    assert not sa.inspect(SqlProjectIdentity).attrs.agent_id.deferred
    assert [
        column.type.compile(dialect=dialect)
        for dialect in (mysql.dialect(), postgresql.dialect(), sqlite.dialect())
    ] == ["BINARY(16)", "BYTEA", "BLOB"]


def test_upgrade_preserves_rows_and_appends_only_agent_id(db_uri: str, engine: sa.Engine) -> None:
    table = SqlProjectIdentity.__table__
    with engine.begin() as connection:
        connection.execute(
            table.insert(),
            {
                "workspace_id": 0,
                "project_id": "a" * 32,
                "id": "b" * 32,
                "name": "Reviewer",
                "instructions": "Review changes",
                "created_at": 1,
            },
        )
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    before = sa.inspect(engine).get_columns(_TABLE)
    indexes = sa.inspect(engine).get_indexes(_TABLE)
    _migrate_on_one_connection(engine, _REVISION)
    inspector = sa.inspect(engine)
    after = inspector.get_columns(_TABLE)
    assert [column["name"] for column in after] == [column["name"] for column in before] + [
        "agent_id"
    ]
    assert after[-1]["nullable"] and after[-1]["default"] is None
    assert inspector.get_indexes(_TABLE) == indexes
    assert not inspector.get_foreign_keys(_TABLE)
    with engine.begin() as connection:
        assert connection.execute(sa.select(table.c.agent_id)).scalar_one() is None
        connection.execute(table.update().values(agent_id="c" * 32))
        assert connection.execute(sa.select(table.c.agent_id)).scalar_one() == "c" * 32
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    with engine.connect() as connection:
        assert connection.execute(sa.text(f"SELECT count(*) FROM {_TABLE}")).scalar_one() == 1


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_failed_version_stamp(
    db_uri: str, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    with engine.begin() as connection:
        connection.execute(
            SqlProjectIdentity.__table__.insert(),
            {
                "workspace_id": 0,
                "project_id": "a" * 32,
                "id": "b" * 32,
                "name": "Reviewer",
                "instructions": "Keep these instructions",
                "created_at": 1,
            },
        )
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    _migrate_on_one_connection(engine, start)
    if not upgrading:
        with engine.begin() as connection:
            connection.execute(SqlProjectIdentity.__table__.update().values(agent_id="c" * 32))

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise RuntimeError("version stamp interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    if not upgrading and engine.dialect.name == "sqlite":
        inspector = sa.inspect(engine)
        assert "agent_id" in {column["name"] for column in inspector.get_columns(_TABLE)}
        assert f"_alembic_tmp_{_TABLE}" not in inspector.get_table_names()
        with engine.connect() as connection:
            assert (
                connection.execute(sa.select(SqlProjectIdentity.__table__.c.agent_id)).scalar_one()
                == "c" * 32
            )
    assert start in _current_revisions(engine)
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert target in _current_revisions(engine)
    assert (
        any(column["name"] == "agent_id" for column in sa.inspect(engine).get_columns(_TABLE))
        == upgrading
    )

    # Model a committed schema change whose version stamp was not saved.
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :start WHERE version_num = :target"),
            {"start": start, "target": target},
        )
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert target in _current_revisions(engine)
    columns = SqlProjectIdentity.__table__.c
    with engine.connect() as connection:
        assert connection.execute(
            sa.select(columns.name, columns.instructions, columns.created_at)
        ).one() == ("Reviewer", "Keep these instructions", 1)


def test_sqlite_agent_reference_has_uuid_length_check(db_uri: str, engine: sa.Engine) -> None:
    if engine.dialect.name not in {"sqlite", "cloudflare_d1"}:
        pytest.skip("SQLite-specific value bounds")
    table = SqlProjectIdentity.__table__
    with engine.begin() as connection:
        connection.execute(
            table.insert(),
            {
                "workspace_id": 0,
                "project_id": "a" * 32,
                "id": "b" * 32,
                "name": "Reviewer",
                "instructions": "",
                "created_at": 1,
            },
        )
    for invalid in (b"", b"x" * 15, b"x" * 17):
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text(f"UPDATE {_TABLE} SET agent_id = :value"), {"value": invalid}
            )
