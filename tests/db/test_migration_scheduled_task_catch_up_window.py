"""Migration ``bfb223ba0a8b`` adds an empty catch-up window, so existing tasks keep today's runs."""

from __future__ import annotations

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


def test_existing_tasks_keep_missed_runs_missed_and_downgrade_drops_the_window(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'catch_up.db'}"
    get_or_create_engine(uri)
    task = SqlAlchemyScheduledTaskStore(uri).create(
        scheduled_task_id=uuid.uuid4().hex,
        name="zz",
        prompt="zz",
        rrule="FREQ=DAILY",
        user_id=None,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
        host_id=uuid.uuid4().hex,
    )

    clear_engine_cache()
    cfg = _build_alembic_config(uri)
    engine = sa.create_engine(uri)

    def migrate(step, revision: str) -> tuple[set[str], set[str | None]]:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            step(cfg, revision)
        inspector = sa.inspect(engine)
        columns = {column["name"] for column in inspector.get_columns("scheduled_tasks")}
        indexes = {index["name"] for index in inspector.get_indexes("scheduled_tasks")}
        return columns, indexes

    try:
        columns, indexes = migrate(command.downgrade, "c4f825f5c11a")
        assert "catch_up_window_seconds" not in columns
        assert "ix_scheduled_tasks_catch_up" not in indexes
        columns, indexes = migrate(command.upgrade, "bfb223ba0a8b")
        assert "catch_up_window_seconds" in columns
        assert "ix_scheduled_tasks_catch_up" in indexes
    finally:
        engine.dispose()
        clear_engine_cache()

    assert SqlAlchemyScheduledTaskStore(uri).get(task.id).catch_up_window_seconds is None
