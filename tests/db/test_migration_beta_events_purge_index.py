"""Complementary purge indexes and recovery after committed, unstamped DDL."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic import command, op
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, OperationalError

from omnigent.db.beta_factory_models import SqlBetaFactoryEvent
from omnigent.db.utils import (
    _get_current_db_revision,
    get_or_create_engine,
)
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "b6331f2646e7"
_REVISION = "46dcd45ae38a"
_TABLE = "beta_factory_events"
_OLD_INDEX = "ix_beta_factory_events_purge"
_NEW_INDEX = "ix_beta_factory_events_purge_by_stream"
_DAY_LED = ["day", "workspace_id", "project_id", "stream", "id"]
_STREAM_LED = ["stream", "day", "workspace_id", "project_id", "id"]

Step = Callable[[Any, str], None]


@pytest.fixture
def engine(db_uri: str) -> Iterator[Engine]:
    """Return the shared database to head after each test."""
    engine = get_or_create_engine(db_uri)
    yield engine
    _migrate(db_uri, engine, command.upgrade, "head")


def _migrate(db_uri: str, engine: Engine, step: Step, target: str) -> None:
    _migrate_on_one_connection(engine, target, downgrade=step is command.downgrade)


def _hide_old_index(engine: Engine) -> None:
    dialect = engine.dialect.name
    if dialect not in {"mysql", "cockroachdb"}:
        return
    with engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE {_TABLE} ALTER INDEX {_OLD_INDEX} INVISIBLE"
            if dialect == "mysql"
            else f"ALTER INDEX {_TABLE}@{_OLD_INDEX} NOT VISIBLE"
        )


def _assert_schema(engine: Engine, *, upgraded: bool, visible: bool | None = None) -> None:
    indexes = {index["name"]: index for index in sa.inspect(engine).get_indexes(_TABLE)}
    expected = {_OLD_INDEX: _DAY_LED}
    if upgraded:
        expected[_NEW_INDEX] = _STREAM_LED
    assert {name: index["column_names"] for name, index in indexes.items()} == expected
    assert not any(index["unique"] for index in indexes.values())
    if engine.dialect.name == "mysql":
        with engine.connect() as connection:
            states = set(
                connection.execute(
                    sa.text(
                        "SELECT IS_VISIBLE FROM information_schema.statistics "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table "
                        "AND INDEX_NAME = :name"
                    ),
                    {"table": _TABLE, "name": _OLD_INDEX},
                ).scalars()
            )
        assert states == {"YES" if (True if visible is None else visible) else "NO"}
    elif engine.dialect.name == "cockroachdb":
        with engine.connect() as connection:
            states = set(
                connection.execute(
                    sa.text(
                        f"SELECT visible FROM [SHOW INDEXES FROM {_TABLE}] "
                        "WHERE index_name = :name"
                    ),
                    {"name": _OLD_INDEX},
                ).scalars()
            )
        assert states == {True if visible is None else visible}


def test_upgrade_stages_the_index_and_downgrade_restores_visibility(
    db_uri: str, engine: Engine
) -> None:
    """Keep both correctly ordered indexes and all rows across a round trip."""
    # CockroachDB creates fresh schemas from metadata, without visibility DDL.
    _assert_schema(
        engine, upgraded=True, visible=True if engine.dialect.name == "cockroachdb" else None
    )
    events = SqlBetaFactoryEvent.__table__
    row = {
        "workspace_id": 7,
        "project_id": "a" * 32,
        "stream": 2,
        "day": 20_000,
        "id": "b" * 32,
        "payload": {"v": 1},
        "created_at": 1,
    }
    with engine.begin() as connection:
        connection.execute(events.insert(), row)

    _hide_old_index(engine)
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    _assert_schema(engine, upgraded=False)
    assert _get_current_db_revision(engine) == _PREVIOUS
    _hide_old_index(engine)
    _migrate(db_uri, engine, command.upgrade, _REVISION)
    _assert_schema(engine, upgraded=True)
    assert _get_current_db_revision(engine) == _REVISION
    with engine.connect() as connection:
        assert [dict(found._mapping) for found in connection.execute(sa.select(events))] == [row]


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_version_stamp_failure(
    db_uri: str, engine: Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    """A retry skips committed DDL and repeats any changes that rolled back."""
    upgrading = direction == "upgrade"
    step = command.upgrade if upgrading else command.downgrade
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    _migrate(db_uri, engine, command.upgrade, start)
    _hide_old_index(engine)

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise OperationalError("UPDATE alembic_version", {}, RuntimeError("connection lost"))

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(OperationalError):
            _migrate(db_uri, engine, step, target)
    assert _get_current_db_revision(engine) == start
    # PostgreSQL's ordinary downgrade drop rolls back with the failed stamp.
    drop_rolled_back = engine.dialect.name == "postgresql" and not upgrading
    _assert_schema(engine, upgraded=upgrading or drop_rolled_back)

    with monkeypatch.context() as patch:
        create = Mock(side_effect=AssertionError("repeated create"))
        drop = (
            Mock(wraps=op.drop_index)
            if drop_rolled_back
            else Mock(side_effect=AssertionError("repeated drop"))
        )
        execute = Mock(side_effect=AssertionError("repeated visibility change"))
        patch.setattr(op, "create_index", create)
        patch.setattr(op, "drop_index", drop)
        patch.setattr(op, "execute", execute)
        _migrate(db_uri, engine, step, target)
        create.assert_not_called()
        if drop_rolled_back:
            drop.assert_called_once_with(
                _NEW_INDEX, table_name=_TABLE, schema=engine.dialect.default_schema_name
            )
        else:
            drop.assert_not_called()
        execute.assert_not_called()
    _assert_schema(engine, upgraded=upgrading)
    assert _get_current_db_revision(engine) == target


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_failure_between_steps(
    db_uri: str, engine: Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    """Retry a committed create, or restored visibility followed by a failed drop."""
    upgrading = direction == "upgrade"
    step = command.upgrade if upgrading else command.downgrade
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    _migrate(db_uri, engine, command.upgrade, start)
    if not upgrading:
        _hide_old_index(engine)
    original_create = op.create_index
    cockroach = engine.dialect.name == "cockroachdb"
    created = False

    def fail_between_steps(*args: Any, **kwargs: Any) -> None:
        nonlocal created
        if upgrading:
            original_create(*args, **kwargs)
            created = True
            if cockroach:
                # Let the migration commit the create before injecting the failure.
                return
        raise OperationalError("DDL", {}, RuntimeError("connection lost between steps"))

    def fail_after_commit(
        conn: sa.Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if created and statement == "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE":
            raise OperationalError(statement, {}, RuntimeError("connection lost after commit"))

    if cockroach and upgrading:
        sa.event.listen(engine, "before_cursor_execute", fail_after_commit)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(op, "create_index" if upgrading else "drop_index", fail_between_steps)
            with pytest.raises(OperationalError):
                _migrate(db_uri, engine, step, target)
    finally:
        if cockroach and upgrading:
            sa.event.remove(engine, "before_cursor_execute", fail_after_commit)
    assert _get_current_db_revision(engine) == start
    _assert_schema(engine, upgraded=True, visible=True)

    _migrate(db_uri, engine, step, target)
    _assert_schema(engine, upgraded=upgrading)
    assert _get_current_db_revision(engine) == target


def test_postgres_rebuilds_an_invalid_concurrent_index(db_uri: str, engine: Engine) -> None:
    """An interrupted concurrent build must not leave an unusable replacement."""
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL concurrent index recovery")
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    events = SqlBetaFactoryEvent.__table__
    with engine.begin() as connection:
        connection.execute(
            events.insert(),
            [
                {
                    "workspace_id": 7,
                    "project_id": "a" * 32,
                    "stream": 2,
                    "day": 20_000,
                    "id": digit * 32,
                    "payload": {"v": 1},
                    "created_at": 1,
                }
                for digit in ("b", "c")
            ],
        )
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        with pytest.raises(DBAPIError):
            connection.execute(
                sa.text(f"CREATE UNIQUE INDEX CONCURRENTLY {_NEW_INDEX} ON {_TABLE} (stream)")
            )
        assert (
            connection.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": _NEW_INDEX},
            ).scalar_one()
            is False
        )
    _migrate(db_uri, engine, command.upgrade, _REVISION)
    _assert_schema(engine, upgraded=True)
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": _NEW_INDEX},
            ).scalar_one()
            is True
        )


@pytest.mark.parametrize(
    ("table", "index", "revision", "previous", "retain_index", "removes_index"),
    [
        (
            "agents",
            "ix_agents_owner_project_created",
            "b6331f2646e7",
            "84d572255c16",
            False,
            False,
        ),
        (_TABLE, _NEW_INDEX, _REVISION, _PREVIOUS, False, False),
        (
            "beta_factory_docs",
            "ix_beta_factory_docs_oldest",
            "c4e8a136d702",
            _REVISION,
            False,
            False,
        ),
        (
            "beta_factory_docs",
            "ix_beta_factory_docs_oldest",
            "d8f2a6c913b0",
            "7a1d9c4e82b6",
            True,
            True,
        ),
        (
            "project_ticket_sessions",
            "ix_project_ticket_sessions_created",
            "e65ac7910b42",
            "c4e8a136d702",
            False,
            False,
        ),
        (
            "project_tickets",
            "ix_project_tickets_owner",
            "7a1d9c4e82b6",
            "e65ac7910b42",
            True,
            False,
        ),
        (
            "project_tickets",
            "ix_project_tickets_assignee",
            "7a1d9c4e82b6",
            "e65ac7910b42",
            True,
            False,
        ),
        (
            "project_tickets",
            "ix_project_tickets_kind",
            "7a1d9c4e82b6",
            "e65ac7910b42",
            True,
            False,
        ),
    ],
)
def test_postgres_recovery_and_downgrade_preserve_a_shadow_index(
    db_uri: str,
    engine: Engine,
    table: str,
    index: str,
    revision: str,
    previous: str,
    retain_index: bool,
    removes_index: bool,
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL schema-qualified index resolution")
    _migrate(db_uri, engine, command.downgrade, previous if removes_index else revision)
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE SCHEMA migration_shadow"))
        connection.execute(sa.text("CREATE TABLE migration_shadow.unrelated (value integer)"))
        connection.execute(sa.text(f"CREATE INDEX {index} ON migration_shadow.unrelated (value)"))
        connection.execute(
            sa.text(
                "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(:name)"
            ),
            {"name": f"public.{index}"},
        )
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :revision"), {"revision": previous}
        )
    shadow_engine = sa.create_engine(
        engine.url, connect_args={"options": "-csearch_path=migration_shadow,public"}
    )
    try:
        _migrate(db_uri, shadow_engine, command.upgrade, revision)
        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": f"public.{index}"},
            ).scalar_one_or_none() is (None if removes_index else True)
        if removes_index:
            indexes = sa.inspect(engine).get_indexes(table)
            assert {entry["name"]: entry["column_names"] for entry in indexes} == {
                "ix_beta_factory_docs_expiry": [
                    "expires_day",
                    "workspace_id",
                    "project_id",
                    "kind",
                    "doc_key",
                ]
            }
            assert not any(entry["unique"] for entry in indexes)
        assert sa.inspect(engine).has_index("unrelated", index, schema="migration_shadow")
        _migrate(db_uri, shadow_engine, command.downgrade, previous)
        assert sa.inspect(engine).has_index(table, index, schema="public") is retain_index
        assert sa.inspect(engine).has_index("unrelated", index, schema="migration_shadow")
    finally:
        shadow_engine.dispose()
        with engine.begin() as connection:
            connection.execute(sa.text("DROP SCHEMA migration_shadow CASCADE"))
