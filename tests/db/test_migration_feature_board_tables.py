"""The feature-branch board's tables and columns land on Factory's schema and roll back."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config

_PREVIOUS = "2f989bb985f7"
_REVISION = "19178eacd332"
_TABLES = (
    "project_ticket_counters",
    "project_kpi_revisions",
    "usage_events",
    "project_daily_cost",
)
_COLUMNS = {
    "project_tickets": {"status", "plan", "number"},
    "project_identities": {"model", "scope", "project_agent_id"},
    "project_shares": {"role"},
    "projects": {"mandate", "ticket_stages", "main_session_id"},
    "scheduled_tasks": {"project_identity_id", "catch_up_window_seconds"},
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
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'board.db'}")
    _migrate(engine, "upgrade", _PREVIOUS)
    try:
        yield engine
    finally:
        engine.dispose()


def _columns(engine: sa.Engine, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(engine).get_columns(table)}


def _checks(engine: sa.Engine, table: str) -> set[str]:
    return {check["name"] for check in sa.inspect(engine).get_check_constraints(table)}


def test_upgrade_adds_the_board_schema_and_downgrade_removes_it(engine: sa.Engine) -> None:
    assert not set(_TABLES) & set(sa.inspect(engine).get_table_names())
    assert "ck_memories_actor_type" in _checks(engine, "memories")

    _migrate(engine, "upgrade", _REVISION)
    sa.inspect(engine).clear_cache()
    assert set(_TABLES) <= set(sa.inspect(engine).get_table_names())
    for table, columns in _COLUMNS.items():
        assert columns <= _columns(engine, table), table
    assert "ck_memories_owner_type" in _checks(engine, "memories")
    assert "ck_memories_actor_type" not in _checks(engine, "memories")

    _migrate(engine, "downgrade", _PREVIOUS)
    assert not set(_TABLES) & set(sa.inspect(engine).get_table_names())
    for table, columns in _COLUMNS.items():
        assert not columns & _columns(engine, table), table
    assert "ck_memories_actor_type" in _checks(engine, "memories")


def test_upgrade_is_retry_safe_after_a_partial_run(engine: sa.Engine) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("ALTER TABLE project_shares ADD COLUMN role VARCHAR(16)"))

    _migrate(engine, "upgrade", _REVISION)

    assert "role" in _columns(engine, "project_shares")
    assert set(_TABLES) <= set(sa.inspect(engine).get_table_names())
