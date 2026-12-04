"""The assistant_profiles table lands on the feature board's schema and rolls back."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from omnigent.db.db_models import SqlAssistantProfile
from omnigent.db.utils import _build_alembic_config

_PREVIOUS = "19178eacd332"
_REVISION = "4e9b1d7a3c52"
_TABLE = "assistant_profiles"
_COLUMNS = {
    "workspace_id",
    "owner_user_id",
    "session_id",
    "enabled",
    "last_seen_position",
    "settings",
    "created_at",
    "updated_at",
}


def _migrate(engine: sa.Engine, step: str, target: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        getattr(command, step)(config, target)
        connection.commit()


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[sa.Engine]:
    """A private SQLite database at the revision before this one."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'otto.db'}")
    _migrate(engine, "upgrade", _PREVIOUS)
    try:
        yield engine
    finally:
        engine.dispose()


def _tables(engine: sa.Engine) -> set[str]:
    return set(sa.inspect(engine).get_table_names())


def test_upgrade_creates_the_profile_table_and_downgrade_removes_it(engine: sa.Engine) -> None:
    assert _TABLE not in _tables(engine)

    _migrate(engine, "upgrade", _REVISION)
    inspector = sa.inspect(engine)
    inspector.clear_cache()
    assert _TABLE in set(inspector.get_table_names())
    assert {column["name"] for column in inspector.get_columns(_TABLE)} == _COLUMNS
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == [
        "workspace_id",
        "owner_user_id",
    ]

    _migrate(engine, "downgrade", _PREVIOUS)
    assert _TABLE not in _tables(engine)


def test_migrated_columns_match_the_orm_model(engine: sa.Engine) -> None:
    _migrate(engine, "upgrade", _REVISION)

    model_columns = {column.name for column in SqlAssistantProfile.__table__.columns}
    migrated_columns = {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
    assert migrated_columns == model_columns == _COLUMNS


def test_session_defaults_are_enabled_and_unseen(engine: sa.Engine) -> None:
    _migrate(engine, "upgrade", _REVISION)

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO assistant_profiles "
                "(workspace_id, owner_user_id, created_at, updated_at) "
                "VALUES (0, 'alice@example.com', 1, 1)"
            )
        )
        row = connection.execute(
            sa.text(
                "SELECT session_id, enabled, last_seen_position FROM assistant_profiles"
                " WHERE owner_user_id = 'alice@example.com'"
            )
        ).one()

    assert row == (None, 1, 0)


def test_upgrade_is_retry_safe_after_a_partial_run(engine: sa.Engine) -> None:
    # An interrupted run can leave the table created but the revision not yet recorded.
    _migrate(engine, "upgrade", _REVISION)
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :previous"),
            {
                "previous": _PREVIOUS,
            },
        )

    _migrate(engine, "upgrade", _REVISION)

    assert {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)} == _COLUMNS
