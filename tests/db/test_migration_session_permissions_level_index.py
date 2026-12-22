"""The saved-input/comment-level merge (403709079de4) and the grant level index (5b8ebbc6c7be).

``4ba762d9ce13`` (saved-input index) and ``d8dd558fda70`` (comment level) both revise
``c41f7a92d5b6``, so a database may have applied either one, both or neither. The merge
joins them without changing either schema; the level index builds on the merge.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic import command, op
from alembic.config import Config
from alembic.runtime.migration import HeadMaintainer
from alembic.script import ScriptDirectory
from sqlalchemy.exc import OperationalError

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.utils import (
    _build_alembic_config,
    _get_head_db_revision,
    _initialize_or_verify_schema,
    clear_engine_cache,
    get_or_create_engine,
)

_COMMON = "c41f7a92d5b6"
_SAVED_INPUTS = "4ba762d9ce13"
_COMMENT_LEVEL = "d8dd558fda70"
_MERGE = "403709079de4"
_REVISION = "5b8ebbc6c7be"
_TABLE = "session_permissions"
_INDEX = "ix_session_permissions_conversation_level"
_COLUMNS = ["workspace_id", "conversation_id", "level", "user_id"]
_CONVERSATION_INDEX = "ix_session_permissions_conversation_id"
_SAVED_INPUT_INDEX = "ix_conversation_items_pending_status_position"
_CONVERSATION = bytes([9]) * 16
# Levels every revision admits; the comment level (5) needs d8dd558fda70.
_GRANTS = [
    (0, "owner@example.com", 4),
    (0, "editor@example.com", 2),
    (17, "reader@example.com", 1),
]


def _migrate(engine: sa.Engine, revision: str, *, downgrade: bool = False) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        config.attributes["connection"] = connection
        (command.downgrade if downgrade else command.upgrade)(config, revision)
        connection.commit()


def _versions(engine: sa.Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars()
        )


def _indexes(engine: sa.Engine, table: str) -> dict[str | None, list[str | None]]:
    return {
        index["name"]: index["column_names"] for index in sa.inspect(engine).get_indexes(table)
    }


def _insert(engine: sa.Engine, rows: list[tuple[int, str, int]]) -> None:
    table = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    with engine.begin() as connection:
        connection.execute(
            table.insert(),
            [
                {
                    "workspace_id": ws,
                    "user_id": user,
                    "conversation_id": _CONVERSATION,
                    "level": lv,
                }
                for ws, user, lv in rows
            ],
        )


def _grants(engine: sa.Engine) -> set[tuple[int, str, int]]:
    with engine.connect() as connection:
        rows = connection.execute(sa.text(f"SELECT workspace_id, user_id, level FROM {_TABLE}"))
        return {(row.workspace_id, row.user_id, row.level) for row in rows}


def _assert_head_schema(engine: sa.Engine) -> None:
    """Both parents' schemas and the level index, under one version row."""
    assert _versions(engine) == {_get_head_db_revision(engine.url.render_as_string(False))}
    indexes = _indexes(engine, _TABLE)
    assert indexes[_INDEX] == _COLUMNS
    assert indexes[_CONVERSATION_INDEX] == ["workspace_id", "conversation_id", "user_id"]
    assert _SAVED_INPUT_INDEX in _indexes(engine, "conversation_items")
    # The comment level is admitted, so d8dd558fda70's constraint is in place.
    _insert(engine, [(0, "commenter@example.com", 5)])


@pytest.fixture
def engine(db_uri: str) -> Iterator[sa.Engine]:
    """Return the shared database to head after each test."""
    engine = get_or_create_engine(db_uri)
    try:
        yield engine
    finally:
        _migrate(engine, "head")


def test_the_level_index_builds_on_the_merge() -> None:
    config = Config()
    config.set_main_option("script_location", os.path.join("omnigent", "db", "migrations"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    merge = script.get_revision(_MERGE)
    assert merge is not None
    assert set(merge.down_revision or ()) == {_SAVED_INPUTS, _COMMENT_LEVEL}
    for parent in (_SAVED_INPUTS, _COMMENT_LEVEL):
        revision = script.get_revision(parent)
        assert revision is not None
        assert revision.down_revision == _COMMON
    lineage = {revision.revision for revision in script.iterate_revisions(heads[0], "base")}
    assert {_MERGE, _REVISION} <= lineage
    index_revision = script.get_revision(_REVISION)
    assert index_revision is not None
    assert index_revision.down_revision == _MERGE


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


@pytest.mark.parametrize("deployed", [_COMMON, _SAVED_INPUTS, _COMMENT_LEVEL])
def test_each_deployed_revision_upgrades_to_one_head(engine: sa.Engine, deployed: str) -> None:
    """Databases at the shared parent, main's revision or the comment-level branch."""
    _migrate(engine, _COMMON, downgrade=True)
    if deployed != _COMMON:
        _migrate(engine, deployed)
    assert _versions(engine) == {deployed}
    _insert(engine, _GRANTS)

    _migrate(engine, "head")

    _assert_head_schema(engine)
    assert set(_GRANTS) <= _grants(engine)


@pytest.mark.parametrize("parent", [_SAVED_INPUTS, _COMMENT_LEVEL])
def test_downgrade_through_the_merge_keeps_both_parents(engine: sa.Engine, parent: str) -> None:
    grants = [*_GRANTS, (0, "commenter@example.com", 5)]
    _insert(engine, grants)

    _migrate(engine, _MERGE, downgrade=True)
    assert _versions(engine) == {_MERGE}
    assert _INDEX not in _indexes(engine, _TABLE)
    assert _grants(engine) == set(grants)

    # Leaving the merge restores both parent markers and undoes neither schema.
    _migrate(engine, parent, downgrade=True)
    assert _versions(engine) == {_SAVED_INPUTS, _COMMENT_LEVEL}
    assert _INDEX not in _indexes(engine, _TABLE)
    assert _CONVERSATION_INDEX in _indexes(engine, _TABLE)
    assert _SAVED_INPUT_INDEX in _indexes(engine, "conversation_items")
    assert _grants(engine) == set(grants)

    _migrate(engine, "head")
    assert _versions(engine) == {_get_head_db_revision(engine.url.render_as_string(False))}
    assert _indexes(engine, _TABLE)[_INDEX] == _COLUMNS
    assert _grants(engine) == set(grants)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_version_stamp_failure(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    """A retry skips committed DDL and repeats any change that rolled back."""
    upgrading = direction == "upgrade"
    start, target = (_MERGE, _REVISION) if upgrading else (_REVISION, _MERGE)
    _migrate(engine, _MERGE, downgrade=True)
    _migrate(engine, start)

    def fail_stamp(*args: object, **kwargs: object) -> None:
        raise OperationalError("UPDATE alembic_version", {}, RuntimeError("connection lost"))

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", fail_stamp)
        with pytest.raises(OperationalError):
            _migrate(engine, target, downgrade=not upgrading)
    assert _versions(engine) == {start}
    # PostgreSQL's ordinary downgrade drop rolls back with the failed stamp.
    drop_rolled_back = engine.dialect.name == "postgresql" and not upgrading
    assert (_INDEX in _indexes(engine, _TABLE)) is (upgrading or drop_rolled_back)

    with monkeypatch.context() as patch:
        create = Mock(side_effect=AssertionError("repeated create"))
        drop = (
            Mock(wraps=op.drop_index)
            if drop_rolled_back
            else Mock(side_effect=AssertionError("repeated drop"))
        )
        patch.setattr(op, "create_index", create)
        patch.setattr(op, "drop_index", drop)
        _migrate(engine, target, downgrade=not upgrading)
        create.assert_not_called()
        if drop_rolled_back:
            drop.assert_called_once_with(
                _INDEX, table_name=_TABLE, schema=engine.dialect.default_schema_name
            )
        else:
            drop.assert_not_called()
    assert _versions(engine) == {target}
    assert (_INDEX in _indexes(engine, _TABLE)) is upgrading
