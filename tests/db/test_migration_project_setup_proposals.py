"""Migration ``ced30c8515cc`` adds the Lead's pending setup proposal and the roles it hires."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_TABLES = ("project_setup_proposals", "project_setup_roles")


def _tables(engine: sa.Engine) -> set[str]:
    return set(sa.inspect(engine).get_table_names())


def test_setup_proposal_tables_round_trip_and_rerun(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'setup.db'}"
    get_or_create_engine(uri)
    clear_engine_cache()
    cfg = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        assert set(_TABLES) <= _tables(engine)
        inspector = sa.inspect(engine)
        assert inspector.get_pk_constraint("project_setup_proposals")["constrained_columns"] == [
            "workspace_id",
            "project_id",
        ]
        assert inspector.get_pk_constraint("project_setup_roles")["constrained_columns"] == [
            "workspace_id",
            "project_id",
            "proposal_id",
            "position",
        ]
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "556955b32afa")
        assert not set(_TABLES) & _tables(engine)

        # A run interrupted after one table was created: re-running creates only the other.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE project_setup_roles (workspace_id BIGINT, project_id BLOB, "
                    "proposal_id BLOB, position INTEGER, name BLOB, summary BLOB, "
                    "instructions BLOB, scope BLOB, "
                    "PRIMARY KEY (workspace_id, project_id, proposal_id, position))"
                )
            )
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "ced30c8515cc")
        assert set(_TABLES) <= _tables(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
