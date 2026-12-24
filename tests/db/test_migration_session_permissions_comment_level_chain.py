"""The comment level revision (3fd1939f09ed) in the migration chain.

``3fd1939f09ed`` revises ``4ba762d9ce13`` (saved-input index), so every database
follows one chain to the head.
"""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from omnigent.db.utils import (
    _get_head_db_revision,
    _initialize_or_verify_schema,
    clear_engine_cache,
    get_or_create_engine,
)
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection
from tests.db.test_migration_session_permissions_comment_level import _insert

_BEFORE_SAVED_INPUTS = "c41f7a92d5b6"
_SAVED_INPUTS = "4ba762d9ce13"
_COMMENT_LEVEL = "3fd1939f09ed"
_TABLE = "session_permissions"
_CONVERSATION_INDEX = "ix_session_permissions_conversation_id"
_SAVED_INPUT_INDEX = "ix_conversation_items_pending_status_position"
# Levels every revision admits; the comment level (5) needs 3fd1939f09ed.
_GRANTS = [
    (0, "owner@example.com", 4),
    (0, "editor@example.com", 2),
    (17, "reader@example.com", 1),
]


def _versions(engine: sa.Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars()
        )


def _indexes(engine: sa.Engine, table: str) -> dict[str | None, list[str | None]]:
    return {
        index["name"]: index["column_names"] for index in sa.inspect(engine).get_indexes(table)
    }


def _grants(engine: sa.Engine) -> set[tuple[int, str, int]]:
    with engine.connect() as connection:
        rows = connection.execute(sa.text(f"SELECT workspace_id, user_id, level FROM {_TABLE}"))
        return {(row.workspace_id, row.user_id, row.level) for row in rows}


def _assert_head_schema(engine: sa.Engine) -> None:
    """The earlier schema and the comment level, under one version row."""
    assert _versions(engine) == {_get_head_db_revision(engine.url.render_as_string(False))}
    indexes = _indexes(engine, _TABLE)
    assert indexes[_CONVERSATION_INDEX] == ["workspace_id", "conversation_id", "user_id"]
    assert _SAVED_INPUT_INDEX in _indexes(engine, "conversation_items")
    # The comment level is admitted, so 3fd1939f09ed's constraint is in place.
    _insert(engine, [(0, "commenter@example.com", 5)])


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    """Return the shared database to head after each test."""
    engine = get_or_create_engine(db_uri)
    try:
        yield engine
    finally:
        _migrate_on_one_connection(engine, "head")


def test_the_comment_level_follows_the_saved_input_index() -> None:
    config = Config()
    config.set_main_option("script_location", os.path.join("omnigent", "db", "migrations"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    chain = [_BEFORE_SAVED_INPUTS, _SAVED_INPUTS, _COMMENT_LEVEL]
    for parent, child in itertools.pairwise(chain):
        revision = script.get_revision(child)
        assert revision is not None
        assert revision.down_revision == parent
    lineage = {revision.revision for revision in script.iterate_revisions(heads[0], "base")}
    assert set(chain) <= lineage


@pytest.fixture
def fresh_database(tmp_path: Path) -> Iterator[tuple[str, sa.Engine]]:
    uri = f"sqlite:///{tmp_path / 'fresh.db'}"
    engine = sa.create_engine(uri)
    try:
        yield uri, engine
    finally:
        engine.dispose()
        clear_engine_cache()


def test_a_fresh_database_reaches_one_head(fresh_database: tuple[str, sa.Engine]) -> None:
    uri, engine = fresh_database
    _initialize_or_verify_schema(engine, uri)
    _assert_head_schema(engine)


@pytest.mark.parametrize("deployed", [_BEFORE_SAVED_INPUTS, _SAVED_INPUTS])
def test_each_deployed_revision_upgrades_to_one_head(engine: sa.Engine, deployed: str) -> None:
    """A database at the saved-input index, or at its parent from before it."""
    _migrate_on_one_connection(engine, _BEFORE_SAVED_INPUTS, downgrade=True)
    if deployed != _BEFORE_SAVED_INPUTS:
        _migrate_on_one_connection(engine, deployed)
    assert _versions(engine) == {deployed}
    _insert(engine, _GRANTS)

    _migrate_on_one_connection(engine, "head")

    _assert_head_schema(engine)
    assert set(_GRANTS) <= _grants(engine)


def test_downgrade_to_the_saved_input_index_keeps_its_schema(engine: sa.Engine) -> None:
    commenter = (0, "commenter@example.com", 5)
    _insert(engine, [*_GRANTS, commenter])

    # Leaving the comment level demotes its grants to read; the earlier schema stays.
    reader = (0, "commenter@example.com", 1)
    _migrate_on_one_connection(engine, _SAVED_INPUTS, downgrade=True)
    assert _versions(engine) == {_SAVED_INPUTS}
    assert _CONVERSATION_INDEX in _indexes(engine, _TABLE)
    assert _SAVED_INPUT_INDEX in _indexes(engine, "conversation_items")
    assert _grants(engine) == {*_GRANTS, reader}

    _migrate_on_one_connection(engine, "head")
    assert _versions(engine) == {_get_head_db_revision(engine.url.render_as_string(False))}
    assert _grants(engine) == {*_GRANTS, reader}
