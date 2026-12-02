"""Migration ``bbf8dcdfaedb`` adds a table of persona proposals waiting for the owner."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_TABLE = "project_identity_proposals"
_INDEX = "ix_project_identity_proposals_created"


def _indexes(engine: sa.Engine) -> set[str]:
    return {index["name"] for index in sa.inspect(engine).get_indexes(_TABLE)}


def test_identity_proposals_table_round_trips_and_resumes(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roundtrip.db'}"
    get_or_create_engine(uri)
    clear_engine_cache()
    cfg = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        assert _TABLE in sa.inspect(engine).get_table_names()
        assert sa.inspect(engine).get_pk_constraint(_TABLE)["constrained_columns"] == [
            "workspace_id",
            "project_id",
            "id",
        ]
        assert _INDEX in _indexes(engine)
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "bf6f2b45633b")
        assert _TABLE not in sa.inspect(engine).get_table_names()

        # A run interrupted after MySQL committed the table, before its index: re-running
        # skips the table and adds the index.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    f"CREATE TABLE {_TABLE} (workspace_id BIGINT NOT NULL,"
                    " project_id BLOB NOT NULL, id BLOB NOT NULL,"
                    " identity_id VARCHAR(64) NOT NULL,"
                    " instructions BLOB NOT NULL, reason BLOB NOT NULL,"
                    " base_hash VARCHAR(64) NOT NULL, created_by_user_id VARCHAR(256),"
                    " created_by_session_id BLOB, ticket_id BLOB, created_at BIGINT NOT NULL,"
                    " PRIMARY KEY (workspace_id, project_id, id))"
                )
            )
        assert _INDEX not in _indexes(engine)
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "bbf8dcdfaedb")
        assert _INDEX in _indexes(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
