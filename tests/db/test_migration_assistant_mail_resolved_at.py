"""The ``assistant_mail.resolved_at`` migration (bea6b585b448) and its index."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "6817ae0b1ea2"
_REVISION = "bea6b585b448"


def test_column_and_index_and_a_single_head(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'mail.db'}"
    engine = get_or_create_engine(uri)
    inspector = sa.inspect(engine)
    columns = {column["name"]: column for column in inspector.get_columns("assistant_mail")}
    assert columns["resolved_at"]["nullable"] is True
    indexes = {index["name"]: index for index in inspector.get_indexes("assistant_mail")}
    assert indexes["ix_assistant_mail_open_kind"]["column_names"] == [
        "workspace_id",
        "owner_user_id",
        "kind",
        "resolved_at",
        "deliver_at",
    ]
    assert len(ScriptDirectory.from_config(_build_alembic_config(uri)).get_heads()) == 1

    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    assert "resolved_at" not in {
        c["name"] for c in sa.inspect(engine).get_columns("assistant_mail")
    }
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, _REVISION)
        # A retried upgrade finds both already there.
        command.downgrade(config, _PREVIOUS)
        command.upgrade(config, _REVISION)
    assert "resolved_at" in {c["name"] for c in sa.inspect(engine).get_columns("assistant_mail")}
    # A downgrade that stopped after dropping the index finishes on the next run.
    with engine.begin() as conn:
        conn.execute(sa.text("DROP INDEX ix_assistant_mail_open_kind"))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
    assert "resolved_at" not in {
        c["name"] for c in sa.inspect(engine).get_columns("assistant_mail")
    }
    engine.dispose()
    clear_engine_cache()
