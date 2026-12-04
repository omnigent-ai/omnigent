"""The assistant_needs_you_open table lands on the Activity log's schema and rolls back."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from omnigent.db.db_models import SqlAssistantNeedsYouOpen
from omnigent.db.utils import _build_alembic_config

_PREVIOUS = "df03eeed12b3"
_REVISION = "b71d0c4e9a25"
_TABLE = "assistant_needs_you_open"
_COLUMNS = {"workspace_id", "owner_user_id", "item_key", "kind", "waiting_since", "listed_at"}


def _migrate(engine: sa.Engine, step: str, target: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        getattr(command, step)(config, target)
        connection.commit()


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[sa.Engine]:
    """A private SQLite database at the revision before this one."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'otto-metrics.db'}")
    _migrate(engine, "upgrade", _PREVIOUS)
    try:
        yield engine
    finally:
        engine.dispose()


def test_upgrade_creates_the_table_matching_the_model_and_downgrade_removes_it(
    engine: sa.Engine,
) -> None:
    assert _TABLE not in sa.inspect(engine).get_table_names()

    _migrate(engine, "upgrade", _REVISION)
    inspector = sa.inspect(engine)
    assert {column["name"] for column in inspector.get_columns(_TABLE)} == _COLUMNS
    assert {column.name for column in SqlAssistantNeedsYouOpen.__table__.columns} == _COLUMNS
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == [
        "workspace_id",
        "owner_user_id",
        "item_key",
    ]

    _migrate(engine, "downgrade", _PREVIOUS)
    assert _TABLE not in sa.inspect(engine).get_table_names()
