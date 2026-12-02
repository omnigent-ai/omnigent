"""Migration ``2559190c1924`` adds a table of project ownership offers and their history."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_TABLE = "project_ownership_transfers"
_INDEX = "ix_project_ownership_transfers_recipient"


def _indexes(engine: sa.Engine) -> set[str]:
    return {index["name"] for index in sa.inspect(engine).get_indexes(_TABLE)}


def test_ownership_transfers_table_round_trips_and_resumes(tmp_path: Path) -> None:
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
            command.downgrade(cfg, "bbf8dcdfaedb")
        assert _TABLE not in sa.inspect(engine).get_table_names()

        # A run interrupted after MySQL committed the table, before its index: re-running
        # skips the table and adds the index.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    f"CREATE TABLE {_TABLE} (workspace_id BIGINT NOT NULL,"
                    " project_id BLOB NOT NULL, id BLOB NOT NULL,"
                    " from_user_id VARCHAR(128) NOT NULL, to_user_id VARCHAR(128) NOT NULL,"
                    " old_owner_role VARCHAR(16) NOT NULL,"
                    " keep_old_owner_approver BOOLEAN DEFAULT 0 NOT NULL,"
                    " status VARCHAR(16) NOT NULL, created_at BIGINT NOT NULL,"
                    " expires_at BIGINT NOT NULL, resolved_at BIGINT, resolved_by VARCHAR(128),"
                    " summary BLOB, PRIMARY KEY (workspace_id, project_id, id))"
                )
            )
        assert _INDEX not in _indexes(engine)
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "2559190c1924")
        assert _INDEX in _indexes(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
