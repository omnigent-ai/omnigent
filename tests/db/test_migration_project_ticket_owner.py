"""The ticket owner migration (``bf6f2b45633b``) is additive, reversible and re-runnable."""

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PRIOR_HEAD = "bfb223ba0a8b"
_THIS_REVISION = "bf6f2b45633b"


def _columns(connection: sa.Connection) -> dict[str, dict]:
    return {
        column["name"]: column for column in sa.inspect(connection).get_columns("project_tickets")
    }


def test_owner_column_is_nullable_reversible_and_rerunnable(tmp_path):
    uri = f"sqlite:///{tmp_path / 'ticket-owner.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    ticket = {
        "workspace_id": 0,
        "project_id": b"a" * 16,
        "id": b"b" * 16,
        "title": b"t",
        "description": b"d",
        "status": 0,
        "tags": b"[]",
        "latest_update": b"u",
        "comment_count": 0,
        "next_event_position": 0,
        "requested_by": "alice@example.com",
        "created_at": 1,
        "updated_at": 1,
    }
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _PRIOR_HEAD)
            assert "owner_id" not in _columns(connection)
            table = sa.Table("project_tickets", sa.MetaData(), autoload_with=connection)
            connection.execute(table.insert().values(**ticket))

            command.upgrade(config, _THIS_REVISION)
            assert _columns(connection)["owner_id"]["nullable"] is True
            upgraded = sa.Table("project_tickets", sa.MetaData(), autoload_with=connection)
            row = connection.execute(upgraded.select()).mappings().one()
            assert row["owner_id"] is None and row["requested_by"] == "alice@example.com"

            # A run interrupted after the DDL committed runs again cleanly.
            command.stamp(config, _PRIOR_HEAD)
            command.upgrade(config, _THIS_REVISION)
            command.downgrade(config, _PRIOR_HEAD)
            assert "owner_id" not in _columns(connection)
            command.upgrade(config, "head")
    finally:
        engine.dispose()
        clear_engine_cache()
