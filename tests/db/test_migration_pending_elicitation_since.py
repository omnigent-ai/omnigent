"""Pending-period storage survives retries of committed, unstamped schema changes."""

from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, undefer

from omnigent.db.db_models import SqlConversationMetadata
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision, get_or_create_engine
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "ca0c0455121a"
_REVISION = "9c27d4e8b6a1"
_TABLE = "omnigent_conversation_metadata"
_COLUMN = "pending_elicitation_since"
_INTEGER_CHECK = "ck_conversation_metadata_pending_elicitation_since_integer"


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    engine = get_or_create_engine(db_uri)
    try:
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
        with engine.begin() as connection:
            connection.execute(
                SqlConversationMetadata.__table__.insert(),
                {"workspace_id": 0, "id": "a" * 32, "kind": 1, "git_branch": "main"},
            )
        yield engine
    finally:
        _migrate_on_one_connection(engine, "head")


def test_column_round_trip_and_explicit_model_access(engine: sa.Engine) -> None:
    before = sa.inspect(engine).get_columns(_TABLE)
    indexes = sa.inspect(engine).get_indexes(_TABLE)
    checks = {check["name"] for check in sa.inspect(engine).get_check_constraints(_TABLE)}
    _migrate_on_one_connection(engine, _REVISION)
    after = sa.inspect(engine).get_columns(_TABLE)
    assert [column["name"] for column in after] == [column["name"] for column in before] + [
        _COLUMN
    ]
    assert isinstance(after[-1]["type"], sa.Integer)
    assert after[-1]["nullable"] and after[-1]["default"] is None
    assert sa.inspect(engine).get_indexes(_TABLE) == indexes
    with Session(engine) as session:
        row = session.scalars(sa.select(SqlConversationMetadata)).one()
        with pytest.raises(InvalidRequestError, match=_COLUMN):
            _ = row.pending_elicitation_since
    for value in (42, None):
        with Session(engine) as session, session.begin():
            row = session.scalars(
                sa.select(SqlConversationMetadata).options(
                    undefer(SqlConversationMetadata.pending_elicitation_since)
                )
            ).one()
            assert row.pending_elicitation_since == (None if value == 42 else 42)
            row.pending_elicitation_since = value
        with engine.connect() as connection:
            assert (
                connection.execute(
                    sa.select(SqlConversationMetadata.pending_elicitation_since)
                ).scalar_one()
                == value
            )
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert [column["name"] for column in sa.inspect(engine).get_columns(_TABLE)] == [
        column["name"] for column in before
    ]
    assert {check["name"] for check in sa.inspect(engine).get_check_constraints(_TABLE)} == checks


@pytest.mark.parametrize("schema", ["migration", "metadata"])
@pytest.mark.parametrize("storage_type", ["text", "blob"])
def test_sqlite_rejects_non_integer_periods(
    engine: sa.Engine, schema: str, storage_type: str
) -> None:
    if engine.dialect.name not in {"sqlite", "cloudflare_d1"}:
        pytest.skip("SQLite-specific type enforcement")
    if schema == "migration":
        _migrate_on_one_connection(engine, _REVISION)
    else:
        SqlConversationMetadata.__table__.drop(engine)
        SqlConversationMetadata.__table__.create(engine)
    statement = sa.text(
        f"INSERT INTO {_TABLE} (workspace_id, id, kind, {_COLUMN}) VALUES (0, :id, 1, :value)"
    )
    for row_id, value in enumerate((None, 42), start=1):
        with engine.begin() as connection:
            connection.execute(statement, {"id": row_id.to_bytes(16, "big"), "value": value})
            assert (
                connection.execute(
                    sa.text(f"SELECT {_COLUMN} FROM {_TABLE} WHERE id = :id"),
                    {"id": row_id.to_bytes(16, "big")},
                ).scalar_one()
                == value
            )
    invalid = ("a" if storage_type == "text" else b"\x00") * 16_384
    with pytest.raises(sa.exc.IntegrityError, match=_INTEGER_CHECK), engine.begin() as connection:
        connection.execute(statement, {"id": (3).to_bytes(16, "big"), "value": invalid})


def _current_revisions(engine: sa.Engine) -> tuple[str, ...]:
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                sa.text("SELECT version_num FROM alembic_version ORDER BY version_num")
            ).scalars()
        )


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_failed_or_missing_version_stamp(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate_on_one_connection(engine, start)

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise RuntimeError("version stamp interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(RuntimeError, match="version stamp interrupted"):
            _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert start in _current_revisions(engine)
    assert target not in _current_revisions(engine)
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)

    # Model DDL that committed without its version stamp, including transactional backends.
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :start WHERE version_num = :target"),
            {"start": start, "target": target},
        )
    _migrate_on_one_connection(engine, target, downgrade=not upgrading)
    assert target in _current_revisions(engine)
    assert start not in _current_revisions(engine)
    assert (
        _COLUMN in {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
    ) is upgrading
    assert f"_alembic_tmp_{_TABLE}" not in sa.inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert connection.execute(sa.select(SqlConversationMetadata.git_branch)).all() == [
            ("main",)
        ]


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_d1_downgrade_preserves_metadata_across_interruption(tmp_path: Path, event: str) -> None:
    """A D1 rollback must leave the table intact even if its version stamp is interrupted."""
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
                SqlConversationMetadata.__table__.insert(),
                {"workspace_id": 0, "id": "a" * 32, "kind": 1, _COLUMN: 42},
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
