"""Migration ``e669ed1d6da3`` adds a nullable compaction size to project identities."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine


def _columns(engine: sa.Engine) -> dict[str, bool]:
    return {c["name"]: c["nullable"] for c in sa.inspect(engine).get_columns("project_identities")}


def test_compact_tokens_column_round_trips_and_reruns(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'roundtrip.db'}"
    get_or_create_engine(uri)
    clear_engine_cache()
    cfg = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        assert _columns(engine)["compact_tokens"] is True
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "38e0276b368c")
        assert "compact_tokens" not in _columns(engine)
        # A run interrupted after MySQL committed the column: running it again keeps it.
        with engine.begin() as conn:
            conn.execute(
                sa.text("ALTER TABLE project_identities ADD COLUMN compact_tokens INTEGER")
            )
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "e669ed1d6da3")
        assert "compact_tokens" in _columns(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
