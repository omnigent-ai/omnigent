"""Tests for the session-credential migration (5c21404be0f7).

At head the session metadata has the two nullable credential columns. Downgrade drops them,
and running either step again against a schema it already produced is a no-op.
"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_REVISION = "5c21404be0f7"
_PREVIOUS = "b71d0c4e9a25"
_COLUMNS = {"requires_session_credential", "session_credential_epoch"}


def _columns(engine: sa.engine.Engine) -> set[str]:
    return {
        column["name"]
        for column in sa.inspect(engine).get_columns("omnigent_conversation_metadata")
    }


def test_the_credential_columns_go_and_come_back_idempotently(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'credential.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)
    try:
        assert _columns(engine) >= _COLUMNS
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _PREVIOUS)
        assert not _COLUMNS & _columns(engine)
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, _REVISION)
            # A retried run finds the columns already there and leaves them.
            command.stamp(config, _PREVIOUS)
            command.upgrade(config, _REVISION)
        assert _columns(engine) >= _COLUMNS
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _PREVIOUS)
            command.stamp(config, _REVISION)
            command.downgrade(config, _PREVIOUS)
        assert not _COLUMNS & _columns(engine)
    finally:
        clear_engine_cache()
