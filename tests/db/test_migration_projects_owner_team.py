"""The projects owning-team column: reads on a schema from before it, the upgrade, a
downgrade that keeps it, its size bound, and recovery after an interrupted change."""

import re
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProject
from omnigent.db.utils import (
    _build_alembic_config,
    _get_current_db_revision,
    clear_engine_cache,
    get_or_create_engine,
)
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "0bd57760efae"
_REVISION = "b06f7f99c355"
_TABLE = "projects"
_PROJECT_ID = "b" * 32
_PROJECT = {"workspace_id": 0, "id": _PROJECT_ID, "name": "Platform", "created_at": 1}


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    database = get_or_create_engine(db_uri)
    yield database
    _migrate_on_one_connection(database, "head")


@pytest.fixture
def predecessor_engine(tmp_path: Path) -> Iterator[sa.Engine]:
    """A SQLite file migrated only to the revision before this one, so it has no column."""
    uri = f"sqlite:///{tmp_path / 'predecessor.db'}"
    command.upgrade(_build_alembic_config(uri), _PREVIOUS)
    database = sa.create_engine(uri)
    with database.begin() as connection:
        connection.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, id, name, user_id, created_at) "
                "VALUES (0, :id, 'Platform', 'alice', 1)"
            ),
            {"id": bytes.fromhex(_PROJECT_ID)},
        )
    try:
        yield database
    finally:
        database.dispose()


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


@pytest.fixture(params=["sqlite", "cloudflare_d1+local_sqlite"])
def autocommit_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[sa.Engine]:
    """SQLite and the D1 shim with every statement committed, at this revision."""
    # Reuse the local D1 dialect and Alembic registration from the migration tests.
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "autocommit.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _REVISION)
    database = sa.create_engine(f"{request.param}:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        yield database
    finally:
        database.dispose()


def _project_fields(database: sa.Engine) -> tuple[object, ...]:
    table = SqlProject.__table__
    with database.connect() as connection:
        return tuple(
            connection.execute(sa.select(table.c.name, table.c.user_id, table.c.created_at)).one()
        )


def _owner_teams(database: sa.Engine) -> list[object]:
    with database.connect() as connection:
        return connection.execute(sa.text(f"SELECT owner_team FROM {_TABLE}")).scalars().all()


def _columns(database: sa.Engine) -> list[str]:
    return [column["name"] for column in sa.inspect(database).get_columns(_TABLE)]


def test_generic_project_reads_never_name_the_column_on_a_schema_from_before_it(
    predecessor_engine: sa.Engine,
) -> None:
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    sa.event.listen(predecessor_engine, "before_cursor_execute", record)
    with Session(predecessor_engine) as session:
        project = session.get(SqlProject, (0, _PROJECT_ID))
        listed = session.scalars(sa.select(SqlProject)).all()
        assert project is not None and project.name == "Platform"
        assert [item.id for item in listed] == [_PROJECT_ID]
        # Raiseload: a stray read fails here instead of querying a missing column.
        with pytest.raises(sa.exc.InvalidRequestError):
            _ = project.owner_team
    sa.event.remove(predecessor_engine, "before_cursor_execute", record)
    assert statements and not [statement for statement in statements if "owner_team" in statement]


def test_factory_project_reads_map_the_owning_team(db_uri: str) -> None:
    """Factory's project reads name the column, so they run only once it exists."""
    from omnigent.factory.runtime import _ProjectReader

    reader, database = _ProjectReader(db_uri), get_or_create_engine(db_uri)
    table = SqlProject.__table__
    with database.begin() as connection:
        connection.execute(table.insert(), {**_PROJECT, "user_id": "alice"})
    assert reader.get(_PROJECT_ID).owner_team is None
    with database.begin() as connection:
        connection.execute(table.update().values(owner_team="platform"))
    assert reader.get(_PROJECT_ID).owner_team == "platform"
    assert reader.get_many([_PROJECT_ID])[_PROJECT_ID].owner_team == "platform"


def test_upgrade_appends_only_owner_team_and_downgrade_keeps_it(
    predecessor_engine: sa.Engine,
) -> None:
    table = SqlProject.__table__
    engine = predecessor_engine
    before = _columns(engine)
    indexes = sa.inspect(engine).get_indexes(_TABLE)
    _migrate_on_one_connection(engine, _REVISION)
    after = sa.inspect(engine).get_columns(_TABLE)
    assert [column["name"] for column in after] == [*before, "owner_team"]
    assert after[-1]["nullable"] and after[-1]["default"] is None
    assert sa.inspect(engine).get_indexes(_TABLE) == indexes
    # The project saved before the revision has no team; a team value round-trips.
    assert _owner_teams(engine) == [None]
    with engine.begin() as connection:
        connection.execute(table.update().values(owner_team="platform"))
    assert _owner_teams(engine) == ["platform"]
    # A compatibility downgrade keeps the column and the stored team.
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert _get_current_db_revision(engine) == _PREVIOUS
    assert _columns(engine).count("owner_team") == 1
    assert _owner_teams(engine) == ["platform"]
    _migrate_on_one_connection(engine, _REVISION)
    assert _columns(engine).count("owner_team") == 1
    assert _owner_teams(engine) == ["platform"]
    assert _project_fields(engine) == ("Platform", "alice", 1)


def _fail_stamp(*args: object, **kwargs: object) -> None:
    raise RuntimeError("version stamp interrupted")


def _lose_stamp(database: sa.Engine, start: str, target: str) -> None:
    """Model a committed schema change whose version stamp was not saved."""
    with database.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :start WHERE version_num = :target"),
            {"start": start, "target": target},
        )


def test_upgrade_retries_after_a_failed_or_lost_stamp(
    predecessor_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = predecessor_engine
    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", _fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, _REVISION)
    assert _get_current_db_revision(engine) == _PREVIOUS
    _migrate_on_one_connection(engine, _REVISION)
    assert _get_current_db_revision(engine) == _REVISION
    _lose_stamp(engine, _PREVIOUS, _REVISION)
    _migrate_on_one_connection(engine, _REVISION)
    assert _get_current_db_revision(engine) == _REVISION
    assert _columns(engine).count("owner_team") == 1
    assert _project_fields(engine) == ("Platform", "alice", 1)


def test_downgrade_retries_after_a_failed_or_lost_stamp(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = SqlProject.__table__
    # Later migrations sit above this one, so step down to it first; the
    # assertion below then stays start-relative for branches that stack more
    # migrations on top of _REVISION.
    _migrate_on_one_connection(engine, _REVISION, downgrade=True)
    start = _get_current_db_revision(engine)
    with engine.begin() as connection:
        connection.execute(table.insert(), {**_PROJECT, "user_id": "alice"})
        connection.execute(table.update().values(owner_team="platform"))
    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", _fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    # The interrupted stamp leaves the version where the downgrade started
    # (this revision, after the step down above).
    assert _get_current_db_revision(engine) == start
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert _get_current_db_revision(engine) == _PREVIOUS
    _lose_stamp(engine, _REVISION, _PREVIOUS)
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert _get_current_db_revision(engine) == _PREVIOUS
    assert _columns(engine).count("owner_team") == 1
    assert _owner_teams(engine) == ["platform"]
    assert _project_fields(engine) == ("Platform", "alice", 1)


def _projects_schema_and_rows(database: sa.Engine) -> dict[str, object]:
    inspector = sa.inspect(database)
    with database.connect() as connection:
        rows = [tuple(row) for row in connection.execute(sa.text(f"SELECT * FROM {_TABLE}"))]
    return {
        "columns": [
            (column["name"], str(column["type"]), column["nullable"])
            for column in inspector.get_columns(_TABLE)
        ],
        "indexes": sorted(
            (index["name"], tuple(index["column_names"]))
            for index in inspector.get_indexes(_TABLE)
        ),
        "checks": sorted(
            (check.get("name") or "", check["sqltext"])
            for check in inspector.get_check_constraints(_TABLE)
        ),
        "rows": rows,
    }


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_downgrade_leaves_the_table_alone_across_interruption(
    autocommit_engine: sa.Engine, event: str
) -> None:
    """With every statement committed, as on D1, an interrupted downgrade and its retry
    never rebuild the table, so its columns, indexes, checks and rows stay as they were."""
    engine = autocommit_engine
    projects = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    with engine.connect() as connection:
        connection.execute(
            projects.insert().values(
                workspace_id=0,
                id=bytes.fromhex(_PROJECT_ID),
                name="Platform",
                user_id="alice",
                created_at=1,
                owner_team="platform",
            )
        )
    upgraded = _projects_schema_and_rows(engine)
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(" ".join(statement.replace('"', "").split()).upper())

    def interrupt(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        if statement.upper().startswith("UPDATE ALEMBIC_VERSION"):
            raise RuntimeError("injected version-stamp interruption")

    sa.event.listen(engine, "before_cursor_execute", record)
    sa.event.listen(engine, event, interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected version-stamp interruption"):
            _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    finally:
        sa.event.remove(engine, event, interrupt)
    try:
        assert _projects_schema_and_rows(engine) == upgraded
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert any(statement.startswith("UPDATE ALEMBIC_VERSION") for statement in statements)
    assert not [
        statement
        for statement in statements
        if "PROJECTS" in statement
        and re.match(r"(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)\b", statement)
    ]
    assert not sa.inspect(engine).has_table(f"_alembic_tmp_{_TABLE}")
    assert _projects_schema_and_rows(engine) == upgraded
    assert _get_current_db_revision(engine) == _PREVIOUS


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
