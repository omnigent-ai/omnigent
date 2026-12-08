"""Migration ``38e0276b368c`` adds the table that keeps the reliability check's state."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_TABLE = "project_reliability_states"


def test_reliability_states_table_round_trips_and_reruns(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roundtrip.db'}"
    get_or_create_engine(uri)
    clear_engine_cache()
    cfg = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        assert sa.inspect(engine).get_pk_constraint(_TABLE)["constrained_columns"] == [
            "workspace_id",
            "project_id",
        ]
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "556955b32afa")
        assert _TABLE not in sa.inspect(engine).get_table_names()

        # A run interrupted after MySQL committed the table: running it again keeps it.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    f"CREATE TABLE {_TABLE} (workspace_id BIGINT NOT NULL,"
                    " project_id BLOB NOT NULL, state BLOB NOT NULL, updated_at BIGINT NOT NULL,"
                    " PRIMARY KEY (workspace_id, project_id))"
                )
            )
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "38e0276b368c")
        assert _TABLE in sa.inspect(engine).get_table_names()
    finally:
        engine.dispose()
        clear_engine_cache()
