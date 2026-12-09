"""Migration ``a7c3e9d1f4b2`` adds ``ix_hosts_user_live_updated``.

``list_hosts`` reads a user's live hosts newest first by walking this index, so
it must exist at head with the primary key as its suffix, and downgrade must
remove it.
"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_INDEX = "ix_hosts_user_live_updated"


def _host_indexes(engine: sa.Engine) -> dict[str, list[str]]:
    return {
        index["name"]: index["column_names"] for index in sa.inspect(engine).get_indexes("hosts")
    }


def test_index_at_head(tmp_path: Path) -> None:
    engine = get_or_create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    try:
        assert _host_indexes(engine)[_INDEX] == [
            "workspace_id",
            "user_id",
            "deleted_at",
            "updated_at",
            "host_id",
        ]
    finally:
        clear_engine_cache()


def test_downgrade_drops_index(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roundtrip.db'}"
    config = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "a7c3e9d1f4b2")
        assert _INDEX in _host_indexes(engine)
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "6f11a0d98172")
        assert _INDEX not in _host_indexes(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
