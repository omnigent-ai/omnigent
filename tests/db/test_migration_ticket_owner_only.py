"""Remove unused ticket filters without changing owner filters or ticket data."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command, op
from alembic.runtime.migration import HeadMaintainer

from omnigent.db.db_models import SqlProjectTicket
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision
from tests._helpers.statements import recorded_statements
from tests.db.test_migration_ticket_filter_columns import (
    _CONFIGURED_DIALECT,
    _migrate,
)
from tests.db.test_migration_ticket_filter_columns import (
    autocommitting_engine as autocommitting_engine,
)
from tests.db.test_migration_ticket_filter_columns import (
    previous_revision_engine as previous_revision_engine,
)
from tests.db.test_migration_ticket_owner_collation import (
    _collations,
    _columns,
    _ddl,
    _insert_owners,
    _shape,
)

_PREVIOUS = "2f989bb985f7"
_REVISION = "6c4e92a1b7d0"
_TABLE = "project_tickets"
_REMOVED = {"assignee_id", "kind"}
_INDEXES = {"ix_project_tickets_assignee", "ix_project_tickets_kind"}


@pytest.fixture
def engine(previous_revision_engine: sa.Engine) -> sa.Engine:
    _migrate(previous_revision_engine, "upgrade", _PREVIOUS)
    return previous_revision_engine


def _preserved_shape(engine: sa.Engine) -> dict[str, Any]:
    shape = _shape(engine)
    shape["columns"] = [column for column in shape["columns"] if column[0] not in _REMOVED]
    shape["indexes"] = [index for index in shape["indexes"] if index[0] not in _INDEXES]
    shape["checks"] = [
        check for check in shape["checks"] if not any(name in check[0] for name in _REMOVED)
    ]
    if engine.dialect.name == "mysql":
        shape["mysql_columns"] = [c for c in _columns(engine, _TABLE) if c[0] not in _REMOVED]
        shape["collations"] = _collations(engine)
    return shape


def _assert_dropped(engine: sa.Engine) -> None:
    inspector = sa.inspect(engine)
    assert not _REMOVED & {column["name"] for column in inspector.get_columns(_TABLE)}
    assert not _INDEXES & {index["name"] for index in inspector.get_indexes(_TABLE)}
    assert _get_current_db_revision(engine) == _REVISION


def test_upgrade_and_downgrade_preserve_owner_schema_and_values(engine: sa.Engine) -> None:
    project = uuid4().bytes
    _insert_owners(engine, project)
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE project_tickets SET assignee_id = :assignee, kind = 'bug'"),
            {"assignee": uuid4().bytes},
        )
    before = _shape(engine)
    preserved = _preserved_shape(engine)
    with engine.connect() as connection:
        rows = list(
            connection.execute(sa.text("SELECT id, owner_id FROM project_tickets ORDER BY id"))
        )
    with recorded_statements(engines=[engine]) as statements:
        _migrate(engine, "upgrade", _REVISION)
    if engine.dialect.name in {"sqlite", "cloudflare_d1"}:
        assert (
            sum(
                statement.upper().startswith("CREATE TABLE _ALEMBIC_TMP_PROJECT_TICKETS")
                for statement in _ddl(statements)
            )
            == 1
        )
    _assert_dropped(engine)
    assert _preserved_shape(engine) == preserved
    with engine.connect() as connection:
        assert (
            list(
                connection.execute(sa.text("SELECT id, owner_id FROM project_tickets ORDER BY id"))
            )
            == rows
        )
    _migrate(engine, "downgrade", _PREVIOUS)
    assert _shape(engine) == before
    assert _preserved_shape(engine) == preserved
    with engine.connect() as connection:
        assert (
            list(
                connection.execute(sa.text("SELECT id, owner_id FROM project_tickets ORDER BY id"))
            )
            == rows
        )
        assert list(
            connection.execute(sa.text("SELECT assignee_id, kind FROM project_tickets"))
        ) == [(None, None)] * len(rows)
    _migrate(engine, "upgrade", _REVISION)
    _assert_dropped(engine)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("failure_after", range(1, 5))
def test_retry_after_each_schema_step(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str, failure_after: int
) -> None:
    if (
        engine.dialect.name in {"sqlite", "cloudflare_d1"}
        and direction == "upgrade"
        and failure_after > 2
    ):
        pytest.skip(
            "SQLite drops both columns in one batch; separate tests interrupt its rename and stamp"
        )
    preserved = _preserved_shape(engine)
    if direction == "downgrade":
        _migrate(engine, "upgrade", _REVISION)
    target = _REVISION if direction == "upgrade" else _PREVIOUS
    calls = 0

    def interrupt_before_next_step(original: Any) -> Any:
        def invoke(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == failure_after + 1:
                raise RuntimeError("injected schema interruption")
            return original(*args, **kwargs)

        return invoke

    with monkeypatch.context() as patch:
        for method in ("drop_index", "drop_column", "add_column", "create_index", "execute"):
            patch.setattr(op, method, interrupt_before_next_step(getattr(op, method)))
        patch.setattr(
            HeadMaintainer,
            "update_to_step",
            interrupt_before_next_step(HeadMaintainer.update_to_step),
        )
        with pytest.raises(RuntimeError, match="injected schema interruption"):
            _migrate(engine, direction, target)
    assert _preserved_shape(engine) == preserved
    if engine.dialect.name == "mysql" and direction == "upgrade" and failure_after == 2:
        inspector = sa.inspect(engine)
        assert not _INDEXES & {index["name"] for index in inspector.get_indexes(_TABLE)}
        assert {column["name"] for column in inspector.get_columns(_TABLE)} >= _REMOVED
    _migrate(engine, direction, target)
    assert _get_current_db_revision(engine) == target
    assert _preserved_shape(engine) == preserved
    if direction == "upgrade":
        _assert_dropped(engine)
    else:
        inspector = sa.inspect(engine)
        assert {column["name"] for column in inspector.get_columns(_TABLE)} >= _REMOVED
        assert {index["name"] for index in inspector.get_indexes(_TABLE)} >= _INDEXES


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_lost_version_stamp_runs_no_ddl(engine: sa.Engine, direction: str) -> None:
    _migrate(engine, "upgrade", _REVISION)
    if direction == "downgrade":
        _migrate(engine, "downgrade", _PREVIOUS)
        _migrate(engine, "stamp", _REVISION)
        target = _PREVIOUS
    else:
        _migrate(engine, "stamp", _PREVIOUS)
        target = _REVISION
    with recorded_statements(engines=[engine]) as statements:
        _migrate(engine, direction, target)
    assert _ddl(statements) == []
    assert _get_current_db_revision(engine) == target


def test_autocommitting_retry_between_index_and_column_drops(
    autocommitting_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _PREVIOUS)
    preserved = _preserved_shape(engine)

    def interrupt(*_: Any, **__: Any) -> None:
        raise RuntimeError("injected before column drops")

    from alembic.operations import BatchOperations

    with monkeypatch.context() as patch:
        patch.setattr(BatchOperations, "drop_column", interrupt)
        with pytest.raises(RuntimeError, match="injected before column drops"):
            _migrate(engine, "upgrade", _REVISION)
    inspector = sa.inspect(engine)
    assert not _INDEXES & {index["name"] for index in inspector.get_indexes(_TABLE)}
    assert {column["name"] for column in inspector.get_columns(_TABLE)} >= _REMOVED
    _migrate(engine, "upgrade", _REVISION)
    _assert_dropped(engine)
    assert _preserved_shape(engine) == preserved


def test_model_has_only_the_owner_filter() -> None:
    table = SqlProjectTicket.__table__
    assert not _REMOVED & set(table.c.keys())
    indexes = {index.name for index in table.indexes}
    assert not _INDEXES & indexes
    assert {
        "ix_project_tickets_owner",
        "ix_project_tickets_stage",
        "ix_project_tickets_created",
    } <= indexes


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_sqlite_retry_at_the_rebuild_rename_preserves_the_only_copy(
    autocommitting_engine: sa.Engine, event: str
) -> None:
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _PREVIOUS)
    preserved = _preserved_shape(engine)
    with engine.connect() as connection:
        rows = list(
            connection.execute(
                sa.text("SELECT id, title, owner_id FROM project_tickets ORDER BY id")
            )
        )

    def interrupt(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        normalized = " ".join(statement.replace('"', "").split()).upper()
        if normalized.startswith(
            "ALTER TABLE _ALEMBIC_TMP_PROJECT_TICKETS RENAME TO PROJECT_TICKETS"
        ):
            raise RuntimeError("injected rename interruption")

    sa.event.listen(engine, event, interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected rename interruption"):
            _migrate(engine, "upgrade", _REVISION)
    finally:
        sa.event.remove(engine, event, interrupt)
    inspector = sa.inspect(engine)
    assert inspector.has_table(_TABLE) == (event == "after_cursor_execute")
    assert inspector.has_table("_alembic_tmp_project_tickets") == (
        event == "before_cursor_execute"
    )
    _migrate(engine, "upgrade", _REVISION)
    _assert_dropped(engine)
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    assert _preserved_shape(engine) == preserved
    with engine.connect() as connection:
        assert (
            list(
                connection.execute(
                    sa.text("SELECT id, title, owner_id FROM project_tickets ORDER BY id")
                )
            )
            == rows
        )


def test_sqlite_retry_before_stamp_preserves_data(
    autocommitting_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _PREVIOUS)
    preserved = _preserved_shape(engine)
    original = HeadMaintainer.update_to_step
    interrupted = False

    def interrupt_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("injected stamp interruption")
        return original(*args, **kwargs)

    monkeypatch.setattr(HeadMaintainer, "update_to_step", interrupt_once)
    with pytest.raises(RuntimeError, match="injected stamp interruption"):
        _migrate(engine, "upgrade", _REVISION)
    _migrate(engine, "upgrade", _REVISION)
    _assert_dropped(engine)
    assert _preserved_shape(engine) == preserved
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT count(*) FROM project_tickets")).scalar_one() == 3
        )


def test_sqlite_discards_a_stale_temp_table_only_when_the_original_exists(
    autocommitting_engine: sa.Engine,
) -> None:
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _PREVIOUS)
    with engine.connect() as connection:
        connection.execute(sa.text("CREATE TABLE _alembic_tmp_project_tickets (stale INTEGER)"))
    _migrate(engine, "upgrade", _REVISION)
    _assert_dropped(engine)
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT count(*) FROM project_tickets")).scalar_one() == 3
        )


def test_sqlite_reports_when_both_table_copies_are_missing(
    autocommitting_engine: sa.Engine,
) -> None:
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _PREVIOUS)
    with engine.connect() as connection:
        connection.execute(sa.text("DROP TABLE project_tickets"))
    with pytest.raises(
        RuntimeError, match="neither project_tickets nor _alembic_tmp_project_tickets exists"
    ):
        _migrate(engine, "upgrade", _REVISION)


def test_downgrade_ignores_indexes_added_to_the_live_model(engine: sa.Engine) -> None:
    _migrate(engine, "upgrade", _REVISION)
    table = SqlProjectTicket.__table__
    probe = sa.Index("ix_ticket_owner_only_model_probe", table.c.owner_id)
    try:
        _migrate(engine, "downgrade", _PREVIOUS)
        indexes = {index["name"] for index in sa.inspect(engine).get_indexes(_TABLE)}
        assert probe.name not in indexes
        assert indexes >= _INDEXES
    finally:
        table.indexes.remove(probe)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_respects_a_caller_owned_postgres_transaction(
    request: pytest.FixtureRequest, direction: str
) -> None:
    if _CONFIGURED_DIALECT != "postgresql":
        pytest.skip("requires PostgreSQL transactional DDL")
    engine: sa.Engine = request.getfixturevalue("engine")
    if direction == "downgrade":
        _migrate(engine, "upgrade", _REVISION)
    start = _PREVIOUS if direction == "upgrade" else _REVISION
    target = _REVISION if direction == "upgrade" else _PREVIOUS
    before = _shape(engine)
    preserved = _preserved_shape(engine)
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))

    for roll_back in (True, False):
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            getattr(command, direction)(config, target)
            inspector = sa.inspect(connection)
            columns = {column["name"] for column in inspector.get_columns(_TABLE)}
            indexes = {index["name"] for index in inspector.get_indexes(_TABLE)}
            assert columns & _REMOVED == (_REMOVED if direction == "downgrade" else set())
            assert indexes & _INDEXES == (_INDEXES if direction == "downgrade" else set())
            assert (
                connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
                == target
            )
            if roll_back:
                connection.rollback()
        if roll_back:
            assert _shape(engine) == before
            assert _get_current_db_revision(engine) == start
    assert _get_current_db_revision(engine) == target
    assert _preserved_shape(engine) == preserved
