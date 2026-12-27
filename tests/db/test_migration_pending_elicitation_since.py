"""Pending-period storage survives retries of committed, unstamped schema changes."""

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, undefer

from omnigent.db.db_models import SqlConversationMetadata
from omnigent.db.utils import _get_current_db_revision, get_or_create_engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "3fd1939f09ed"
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
@pytest.mark.parametrize("size", [16_384, 65_536])
def test_sqlite_rejects_non_integer_periods(
    engine: sa.Engine, schema: str, storage_type: str, size: int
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
    invalid = "a" * size if storage_type == "text" else b"\x00" * size
    with pytest.raises(sa.exc.IntegrityError, match=_INTEGER_CHECK), engine.begin() as connection:
        connection.execute(statement, {"id": (3).to_bytes(16, "big"), "value": invalid})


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
    assert _get_current_db_revision(engine) == start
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
        assert connection.execute(sa.select(SqlConversationMetadata.git_branch)).all() == [
            ("main",)
        ]
