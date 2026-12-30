"""Scheduled run observations survive retries of unstamped schema changes."""

from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, undefer

from omnigent.db.db_models import SqlScheduledTaskRun
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "9c27d4e8b6a1"
_REVISION = "e7b51a0c3d92"
_TABLE = "scheduled_task_runs"
_COLUMNS = ("execution_outcome", "delivery_stage")
_RUN = "a" * 32
_TASK = "b" * 32


@pytest.fixture
def store(db_uri: str) -> Iterator[SqlAlchemyScheduledTaskStore]:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    _migrate_on_one_connection(store._engine, _PREVIOUS, downgrade=True)
    try:
        yield store
    finally:
        _migrate_on_one_connection(store._engine, "head")


def _columns(engine: sa.Engine) -> dict[str, dict]:
    return {column["name"]: column for column in sa.inspect(engine).get_columns(_TABLE)}


def test_legacy_store_and_schema_round_trip(store: SqlAlchemyScheduledTaskStore) -> None:
    engine = store._engine
    before = _columns(engine)
    indexes = sa.inspect(engine).get_indexes(_TABLE)
    run = store.create_run(_RUN, _TASK, "running", 42)
    assert run.status == "running"
    assert store.get_run(_RUN) == run
    assert store.list_runs(_TASK)[0] == [run]
    _migrate_on_one_connection(engine, _REVISION)
    after = _columns(engine)
    assert set(after) == set(before) | set(_COLUMNS)
    for name in _COLUMNS:
        assert after[name]["nullable"] and after[name]["default"] is None
        with Session(engine) as session:
            row = session.scalars(sa.select(SqlScheduledTaskRun)).one()
            with pytest.raises(InvalidRequestError, match=name):
                getattr(row, name)
        with Session(engine) as session, session.begin():
            row = session.scalars(
                sa.select(SqlScheduledTaskRun).options(undefer(getattr(SqlScheduledTaskRun, name)))
            ).one()
            assert getattr(row, name) is None
            setattr(row, name, 42)
    assert sa.inspect(engine).get_indexes(_TABLE) == indexes
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert set(_columns(engine)) == set(before)
    assert store.get_run(_RUN) == run


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_unstamped_ddl(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    engine = store._engine
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate_on_one_connection(engine, start)

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise RuntimeError("version stamp interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert _get_current_db_revision(engine) == start
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :start"), {"start": start}
        )
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert _get_current_db_revision(engine) == target
    assert set(_COLUMNS).issubset(_columns(engine)) is upgrading
    assert f"_alembic_tmp_{_TABLE}" not in sa.inspect(engine).get_table_names()


@pytest.mark.parametrize("present", _COLUMNS)
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_partly_applied_ddl(
    store: SqlAlchemyScheduledTaskStore, present: str, direction: str
) -> None:
    engine = store._engine
    if engine.dialect.name != "sqlite":
        pytest.skip("simulates SQLite partial DDL")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE {_TABLE} ADD COLUMN {present} SMALLINT "
            f"CONSTRAINT ck_{_TABLE}_{present}_integer "
            f"CHECK ({present} IS NULL OR typeof({present}) = 'integer')"
        )
        if direction == "downgrade":
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _REVISION},
            )
    if direction == "downgrade":
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
        assert set(_COLUMNS).isdisjoint(_columns(engine))
    else:
        _migrate_on_one_connection(engine, _REVISION)
        assert set(_COLUMNS).issubset(_columns(engine))


@pytest.mark.parametrize("column", _COLUMNS)
@pytest.mark.parametrize("schema", ["migration", "metadata"])
def test_sqlite_rejects_non_integer_values(
    store: SqlAlchemyScheduledTaskStore, column: str, schema: str
) -> None:
    engine = store._engine
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite-specific type enforcement")
    if schema == "migration":
        _migrate_on_one_connection(engine, _REVISION)
    else:
        SqlScheduledTaskRun.__table__.drop(engine)
        SqlScheduledTaskRun.__table__.create(engine)
    store.create_run(_RUN, _TASK, "running", 42)
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(sa.text(f"UPDATE {_TABLE} SET {column} = :value"), {"value": "bad"})


def test_d1_downgrade_keeps_columns(tmp_path: Path) -> None:
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "d1.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _REVISION)
    engine = sa.create_engine(f"cloudflare_d1+local_sqlite:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    f"INSERT INTO {_TABLE} (workspace_id, id, scheduled_task_id, status, "
                    "scheduled_at, execution_outcome, delivery_stage) "
                    "VALUES (0, :run, :task, 2, 42, 1, 4)"
                ),
                {"run": bytes.fromhex(_RUN), "task": bytes.fromhex(_TASK)},
            )
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
        assert set(_COLUMNS).issubset(_columns(engine))
        _migrate_on_one_connection(engine, _REVISION)
        with engine.connect() as connection:
            assert connection.execute(
                sa.text(f"SELECT execution_outcome, delivery_stage FROM {_TABLE}")
            ).one() == (1, 4)
    finally:
        engine.dispose()


def test_runs_settle_without_the_columns_while_recording_is_off(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from tests._helpers.import_host_harness import serving_features

    store.create_run(_RUN, _TASK, "running", 42)
    with serving_features(set()):
        run = store.update_run(
            _RUN,
            status="succeeded",
            finished_at=43,
            execution_outcome="completed",
            delivery_stage="turn_ended",
        )
    assert run is not None and run.status == "succeeded"
