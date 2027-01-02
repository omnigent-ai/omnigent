"""Scheduled-task access timestamps survive schema deployment and migration retries."""

from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, undefer

from omnigent.db.db_models import SqlScheduledTask
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision, get_or_create_engine
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "9c27d4e8b6a1"
_REVISION = "f572ab8c91de"
_TABLE = "scheduled_tasks"
_COLUMN = "last_accessed_at"
_INTEGER_CHECK = "ck_scheduled_tasks_last_accessed_at_integer"
_TASK = {
    "id": "a" * 32,
    "name": "nightly",
    "prompt": "Check the queue",
    "rrule": "FREQ=DAILY;BYHOUR=9",
    "agent_id": "b" * 32,
    "timezone": "UTC",
    "created_at": 1,
}


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    engine = get_or_create_engine(db_uri)
    try:
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
        with engine.begin() as connection:
            connection.execute(SqlScheduledTask.metadata.tables[_TABLE].insert(), _TASK)
        yield engine
    finally:
        _migrate_on_one_connection(engine, "head")


def test_column_round_trip_and_explicit_model_access(engine: sa.Engine) -> None:
    before = sa.inspect(engine).get_columns(_TABLE)
    indexes = sa.inspect(engine).get_indexes(_TABLE)
    checks = sa.inspect(engine).get_check_constraints(_TABLE)
    _migrate_on_one_connection(engine, _REVISION)
    after = sa.inspect(engine).get_columns(_TABLE)
    assert [column["name"] for column in after] == [column["name"] for column in before] + [
        _COLUMN
    ]
    timestamp_type = sa.Integer if engine.dialect.name == "cockroachdb" else sa.BigInteger
    assert isinstance(after[-1]["type"], timestamp_type)
    assert after[-1]["nullable"] and after[-1]["default"] is None
    assert sa.inspect(engine).get_indexes(_TABLE) == indexes
    with Session(engine) as session:
        row = session.scalars(sa.select(SqlScheduledTask)).one()
        with pytest.raises(InvalidRequestError, match=_COLUMN):
            _ = row.last_accessed_at
    for value, previous in ((2_500_000_000, None), (None, 2_500_000_000)):
        with Session(engine) as session, session.begin():
            row = session.scalars(
                sa.select(SqlScheduledTask).options(undefer(SqlScheduledTask.last_accessed_at))
            ).one()
            assert row.last_accessed_at == previous
            row.last_accessed_at = value
        with engine.connect() as connection:
            assert (
                connection.execute(sa.select(SqlScheduledTask.last_accessed_at)).scalar_one()
                == value
            )
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert [column["name"] for column in sa.inspect(engine).get_columns(_TABLE)] == [
        column["name"] for column in before
    ]
    assert sa.inspect(engine).get_check_constraints(_TABLE) == checks
    assert sa.inspect(engine).get_indexes(_TABLE) == indexes


@pytest.mark.parametrize("schema", ["migration", "metadata"])
@pytest.mark.parametrize("storage_type", ["text", "blob"])
def test_sqlite_rejects_non_integer_access_times(
    engine: sa.Engine, schema: str, storage_type: str
) -> None:
    if engine.dialect.name not in {"sqlite", "cloudflare_d1"}:
        pytest.skip("SQLite-specific type enforcement")
    if schema == "migration":
        _migrate_on_one_connection(engine, _REVISION)
    else:
        SqlScheduledTask.metadata.tables[_TABLE].drop(engine)
        SqlScheduledTask.metadata.tables[_TABLE].create(engine)
    statement = SqlScheduledTask.metadata.tables[_TABLE].insert()
    for number, value in enumerate((None, 2_500_000_000), start=1):
        values = {**_TASK, "id": f"{number:032x}", _COLUMN: value}
        with engine.begin() as connection:
            connection.execute(statement, values)
            assert (
                connection.execute(
                    sa.select(SqlScheduledTask.last_accessed_at).where(
                        SqlScheduledTask.id == values["id"]
                    )
                ).scalar_one()
                == value
            )
    invalid = ("a" if storage_type == "text" else b"\x00") * 16_384
    with pytest.raises(sa.exc.IntegrityError, match=_INTEGER_CHECK), engine.begin() as connection:
        connection.execute(statement, {**_TASK, "id": "3" * 32, _COLUMN: invalid})


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_failed_or_missing_version_stamp(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate_on_one_connection(engine, start)
    if not upgrading:
        with engine.begin() as connection:
            connection.execute(sa.update(SqlScheduledTask).values(last_accessed_at=2_500_000_000))
    with engine.connect() as connection:
        before = connection.execute(
            sa.select(SqlScheduledTask.id, SqlScheduledTask.name, SqlScheduledTask.prompt)
        ).all()

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise RuntimeError("version stamp interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert _get_current_db_revision(engine) == start
    assert f"_alembic_tmp_{_TABLE}" not in sa.inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlScheduledTask.id, SqlScheduledTask.name, SqlScheduledTask.prompt)
            ).all()
            == before
        )
        if not upgrading and engine.dialect.name == "sqlite":
            # A failed SQLite batch rebuild must roll back the column and its data.
            assert (
                connection.execute(sa.select(SqlScheduledTask.last_accessed_at)).scalar_one()
                == 2_500_000_000
            )
            assert _INTEGER_CHECK in {
                check["name"] for check in sa.inspect(connection).get_check_constraints(_TABLE)
            }
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)

    # Model DDL that committed without its version stamp, including transactional backends.
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :start"), {"start": start}
        )
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert _get_current_db_revision(engine) == target
    assert (
        _COLUMN in {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
    ) is upgrading
    assert f"_alembic_tmp_{_TABLE}" not in sa.inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlScheduledTask.id, SqlScheduledTask.name, SqlScheduledTask.prompt)
            ).all()
            == before
        )


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_d1_downgrade_preserves_tasks_across_interruption(tmp_path: Path, event: str) -> None:
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "autocommit.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _REVISION)
    engine = sa.create_engine(f"cloudflare_d1+local_sqlite:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )

    def snapshot() -> dict[str, object]:
        with engine.connect() as connection:
            return {
                "schema": connection.execute(
                    sa.text(
                        "SELECT type, name, sql, rootpage FROM sqlite_master "
                        "WHERE tbl_name = :table ORDER BY name"
                    ),
                    {"table": _TABLE},
                ).all(),
                "rows": connection.execute(sa.text(f"SELECT * FROM {_TABLE}")).all(),
            }

    def interrupt(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        if statement.upper().startswith("UPDATE ALEMBIC_VERSION"):
            raise RuntimeError("version stamp interrupted")

    try:
        with engine.connect() as connection:
            connection.execute(
                SqlScheduledTask.metadata.tables[_TABLE].insert(),
                {**_TASK, _COLUMN: 2_500_000_000},
            )
        inspector = sa.inspect(engine)
        assert _COLUMN in {column["name"] for column in inspector.get_columns(_TABLE)}
        assert _INTEGER_CHECK in {
            check["name"] for check in inspector.get_check_constraints(_TABLE)
        }
        assert inspector.get_indexes(_TABLE)
        upgraded = snapshot()
        with recorded_statements(engines=[engine]) as statements:
            sa.event.listen(engine, event, interrupt)
            try:
                with pytest.raises(RuntimeError, match="version stamp interrupted"):
                    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
            finally:
                sa.event.remove(engine, event, interrupt)
            assert snapshot() == upgraded
            _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
            assert _get_current_db_revision(engine) == _PREVIOUS
            assert snapshot() == upgraded
            _migrate_on_one_connection(engine, _REVISION)
            assert _get_current_db_revision(engine) == _REVISION
            assert snapshot() == upgraded
        writes = [statement for statement in statements if is_write_statement(statement)]
        assert writes
        assert all(statement.upper().startswith("UPDATE ALEMBIC_VERSION") for statement in writes)
        assert not sa.inspect(engine).has_table(f"_alembic_tmp_{_TABLE}")
    finally:
        engine.dispose()


def test_task_store_works_before_schema_deployment(engine: sa.Engine) -> None:
    assert _get_current_db_revision(engine) == _PREVIOUS
    assert _COLUMN not in {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
    uri = engine.url.render_as_string(hide_password=False)
    with recorded_statements(engines=[engine]) as statements:
        store = SqlAlchemyScheduledTaskStore(uri)
        store.configure_dispatch(True)
        task = store.create(
            scheduled_task_id="c" * 32,
            name="daily",
            prompt="Run checks",
            rrule="FREQ=DAILY;BYHOUR=9",
            user_id="owner@example.test",
            agent_id="b" * 32,
            timezone="UTC",
        )
        assert store.get(task.id) == task
        page, cursor, examined = store.list_owner_page("owner@example.test", limit=10)
        assert page == [task] and cursor is None and examined == 1
        updated = store.update(task.id, name="renamed")
        assert updated is not None and updated.name == "renamed"
        assert updated.next_run_at is not None
        assert store.list_due_tasks(updated.next_run_at) == [updated]
    assert statements
    assert not any(_COLUMN in statement.lower() for statement in statements)
    assert any(
        statement.lstrip().upper().startswith("INSERT INTO SCHEDULED_TASKS")
        for statement in statements
    )
    assert any(
        statement.lstrip().upper().startswith("UPDATE SCHEDULED_TASKS") for statement in statements
    )
