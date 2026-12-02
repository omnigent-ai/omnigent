"""The merge of the Factory tables (086cb9e32408) and scheduled-task notifications
(8e1a06fad781) schema branches (3fd40a1aedd8).

Both branches start from 47d3e8fc3e25, so a database may have applied either one, both
or neither. The merge changes no schema; it only joins Alembic's version rows.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from omnigent.db.utils import (
    _build_alembic_config,
    _get_current_db_revision,
    _get_head_db_revision,
    _initialize_or_verify_schema,
    clear_engine_cache,
)

_COMMON = "47d3e8fc3e25"
_FACTORY = "086cb9e32408"
_NOTIFICATIONS = "8e1a06fad781"
_MERGE_REVISION = "3fd40a1aedd8"


def _migrate(uri: str, engine: sa.Engine, step: str, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        getattr(command, step)(config, revision)


def _versions(engine: sa.Engine) -> set[str]:
    with engine.connect() as conn:
        return set(conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars())


@pytest.fixture
def database(tmp_path: Path) -> Iterator[tuple[str, sa.Engine]]:
    uri = f"sqlite:///{tmp_path / 'merge.db'}"
    engine = sa.create_engine(uri)
    try:
        yield uri, engine
    finally:
        engine.dispose()
        clear_engine_cache()


def test_the_migrations_have_one_head() -> None:
    config = Config()
    config.set_main_option("script_location", os.path.join("omnigent", "db", "migrations"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    # Later migrations build on the merge, not on one of the branches it joined.
    lineage = {revision.revision for revision in script.iterate_revisions(heads[0], "base")}
    assert _MERGE_REVISION in lineage


@pytest.mark.parametrize("starting_revision", ["base", _COMMON, _FACTORY, _NOTIFICATIONS])
def test_merge_reconciles_both_schema_branches(
    database: tuple[str, sa.Engine], starting_revision: str
) -> None:
    """Fresh databases, either deployed branch and their parent gain both schemas and one head."""
    uri, engine = database
    if starting_revision != "base":
        _migrate(uri, engine, "upgrade", starting_revision)
    _migrate(uri, engine, "upgrade", _MERGE_REVISION)

    inspector = sa.inspect(engine)
    assert {"project_tickets", "beta_factory_docs"} <= set(inspector.get_table_names())
    columns = {column["name"] for column in inspector.get_columns("scheduled_tasks")}
    assert "notifications" in columns
    assert _versions(engine) == {_MERGE_REVISION}

    # Downgrading the merge keeps both schemas and restores both parent markers.
    _migrate(uri, engine, "downgrade", _FACTORY)
    assert _versions(engine) == {_FACTORY, _NOTIFICATIONS}
    assert _get_current_db_revision(engine) == tuple(sorted((_FACTORY, _NOTIFICATIONS)))
    assert "project_tickets" in set(sa.inspect(engine).get_table_names())
    _initialize_or_verify_schema(engine, uri)
    assert _versions(engine) == {_get_head_db_revision(uri)}
    assert {"project_tickets", "beta_factory_docs"} <= set(sa.inspect(engine).get_table_names())
