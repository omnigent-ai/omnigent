"""The projects owning-team column, its size bound and recovery after an unstamped change."""

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import DBAPIError

from omnigent.db.db_models import SqlProject
from omnigent.db.utils import _get_current_db_revision, clear_engine_cache, get_or_create_engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "0bd57760efae"
_REVISION = "b06f7f99c355"
_TABLE = "projects"
_PROJECT = {"workspace_id": 0, "id": "b" * 32, "name": "Platform", "created_at": 1}


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    database = get_or_create_engine(db_uri)
    yield database
    _migrate_on_one_connection(database, "head")


@pytest.fixture(params=["migration", "metadata"])
def schema_engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[sa.Engine]:
    """The configured database, migrated; or a SQLite table built from the model."""
    if request.param == "migration":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    database = sa.create_engine(f"sqlite:///{tmp_path / 'metadata.db'}")
    SqlProject.__table__.create(database)
    try:
        yield database
    finally:
        database.dispose()
        clear_engine_cache()


def test_model_owner_team_is_a_deferred_nullable_string() -> None:
    column = SqlProject.__table__.c.owner_team
    assert isinstance(column.type, sa.String) and column.type.length == 128
    assert column.nullable and not column.index and not column.foreign_keys
    assert column.default is None and column.server_default is None
    # A project read names it only when asked, so older schemas keep serving reads.
    owner_team = sa.inspect(SqlProject).attrs.owner_team
    assert owner_team.deferred and owner_team.raiseload
    assert "owner_team" not in str(sa.select(SqlProject).compile())


def test_upgrade_leaves_projects_unowned_and_appends_only_owner_team(engine: sa.Engine) -> None:
    table = SqlProject.__table__
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    with engine.begin() as connection:
        # A project saved before the revision.
        connection.execute(table.insert(), {**_PROJECT, "user_id": "alice"})
    before = sa.inspect(engine).get_columns(_TABLE)
    indexes = sa.inspect(engine).get_indexes(_TABLE)
    _migrate_on_one_connection(engine, _REVISION)
    inspector = sa.inspect(engine)
    after = inspector.get_columns(_TABLE)
    assert [column["name"] for column in after] == [column["name"] for column in before] + [
        "owner_team"
    ]
    assert after[-1]["nullable"] and after[-1]["default"] is None
    assert inspector.get_indexes(_TABLE) == indexes
    with engine.begin() as connection:
        assert connection.execute(sa.select(table.c.owner_team)).scalar_one() is None
        connection.execute(table.update().values(owner_team="platform"))
        assert connection.execute(sa.select(table.c.owner_team)).scalar_one() == "platform"
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert "owner_team" not in {c["name"] for c in sa.inspect(engine).get_columns(_TABLE)}
    with engine.connect() as connection:
        assert connection.execute(sa.text(f"SELECT name FROM {_TABLE}")).scalar_one() == "Platform"


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_failed_version_stamp(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    table = SqlProject.__table__
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    with engine.begin() as connection:
        connection.execute(table.insert(), {**_PROJECT, "user_id": "alice"})
    _migrate_on_one_connection(engine, start)
    if not upgrading:
        with engine.begin() as connection:
            connection.execute(table.update().values(owner_team="platform"))

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise RuntimeError("version stamp interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    if not upgrading and engine.dialect.name == "sqlite":
        # The table rebuild and the stamp share one transaction, so both roll back.
        inspector = sa.inspect(engine)
        assert "owner_team" in {column["name"] for column in inspector.get_columns(_TABLE)}
        assert f"_alembic_tmp_{_TABLE}" not in inspector.get_table_names()
        with engine.connect() as connection:
            assert connection.execute(sa.select(table.c.owner_team)).scalar_one() == "platform"
    assert _get_current_db_revision(engine) == start
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert _get_current_db_revision(engine) == target

    # Model a committed schema change whose version stamp was not saved.
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :start WHERE version_num = :target"),
            {"start": start, "target": target},
        )
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert _get_current_db_revision(engine) == target
    columns = [column["name"] for column in sa.inspect(engine).get_columns(_TABLE)]
    assert columns.count("owner_team") == (1 if upgrading else 0)
    with engine.connect() as connection:
        assert connection.execute(
            sa.select(table.c.name, table.c.user_id, table.c.created_at)
        ).one() == ("Platform", "alice", 1)


def test_owner_team_bounds_stored_bytes(schema_engine: sa.Engine) -> None:
    """Enforces each dialect's ``owner_team`` size bound, as for a share's grantee.

    SQLite and D1 ignore VARCHAR(128) and cap stored bytes at 512 instead, so 128
    characters of four-byte text (exactly 512 bytes) must still be accepted.
    """
    projects = sa.Table(_TABLE, sa.MetaData(), autoload_with=schema_engine)

    def project(owner_team: str) -> sa.Insert:
        return projects.insert().values(
            workspace_id=0,
            id=b"p" * 16,
            name="Platform",
            user_id="alice",
            created_at=1,
            owner_team=owner_team,
        )

    # 129 characters and 513 bytes: over the width everywhere, and over the byte cap on SQLite.
    for oversized in ("a" * 16_384, "😀" * 128 + "a"):
        with pytest.raises(DBAPIError), schema_engine.begin() as conn:
            conn.execute(project(oversized))
    with schema_engine.begin() as conn:
        conn.execute(project("😀" * 128))
