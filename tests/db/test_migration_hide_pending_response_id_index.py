"""Hiding the superseded response-id index, its rollback and retries."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from omnigent.db.db_models import SqlConversationItem
from omnigent.db.utils import _get_current_db_revision
from tests.db.test_migration_beta_events_purge_index import _migrate
from tests.db.test_migration_beta_events_purge_index import engine as engine

_PREVIOUS = "5edec2531dd2"
_REVISION = "a713e4324637"
_TABLE = "conversation_items"
_OLD_INDEX = "ix_conversation_items_response_id"
_NEW_INDEX = "ix_conversation_items_response_position"
_ROW = {
    "workspace_id": 7,
    "conversation_id": "a" * 32,
    "id": "b" * 32,
    "response_id": "pending_input",
    "created_at": 42,
    "status": 2,
    "position": 0,
    "type": 1,
    "data": "{}",
    "search_text": "",
    "created_by": None,
}


def _old_index_visible(engine: Engine) -> bool:
    """Report the optimizer's view of the old index; engines without visibility see it."""
    assert sa.inspect(engine).has_index(_TABLE, _OLD_INDEX)
    dialect = engine.dialect.name
    if dialect not in ("mysql", "cockroachdb"):
        return True
    query = (
        "SELECT IS_VISIBLE = 'YES' FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table AND INDEX_NAME = :name"
        if dialect == "mysql"
        else f"SELECT visible FROM [SHOW INDEXES FROM {_TABLE}] WHERE index_name = :name"
    )
    with engine.connect() as connection:
        states = set(
            connection.execute(sa.text(query), {"table": _TABLE, "name": _OLD_INDEX}).scalars()
        )
    assert len(states) == 1, states
    return bool(states.pop())


def _rows(engine: Engine) -> list[dict[str, object]]:
    with engine.connect() as connection:
        return [dict(row._mapping) for row in connection.execute(sa.select(SqlConversationItem))]


def test_upgrade_hides_the_old_index_and_downgrade_restores_it(
    db_uri: str, engine: Engine
) -> None:
    hides = engine.dialect.name in ("mysql", "cockroachdb")
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    assert _old_index_visible(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(SqlConversationItem), _ROW)
    _migrate(db_uri, engine, command.upgrade, _REVISION)
    assert _old_index_visible(engine) is not hides
    assert sa.inspect(engine).has_index(_TABLE, _NEW_INDEX)
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    assert _old_index_visible(engine)
    assert _rows(engine) == [_ROW]


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_retry_after_version_stamp_failure(
    db_uri: str, engine: Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    upgrading = direction == "upgrade"
    step = command.upgrade if upgrading else command.downgrade
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    _migrate(db_uri, engine, command.upgrade, start)
    with monkeypatch.context() as patch:
        patch.setattr(
            HeadMaintainer,
            "update_to_step",
            Mock(side_effect=OperationalError("stamp", {}, RuntimeError("lost connection"))),
        )
        with pytest.raises(OperationalError):
            _migrate(db_uri, engine, step, target)
    hidden = upgrading and engine.dialect.name in ("mysql", "cockroachdb")
    # The visibility change committed even though the revision stamp did not.
    assert _get_current_db_revision(engine) == start
    assert _old_index_visible(engine) is not hidden
    _migrate(db_uri, engine, step, target)
    assert _get_current_db_revision(engine) == target
    assert _old_index_visible(engine) is not hidden


def test_upgrade_refuses_to_hide_the_only_pending_index(db_uri: str, engine: Engine) -> None:
    if engine.dialect.name not in ("mysql", "cockroachdb"):
        pytest.skip("Only engines with invisible indexes hide the old index")
    new_index = next(
        index for index in SqlConversationItem.__table__.indexes if index.name == _NEW_INDEX
    )
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    new_index.drop(engine)
    try:
        with pytest.raises(RuntimeError, match=_NEW_INDEX):
            _migrate(db_uri, engine, command.upgrade, _REVISION)
        assert _get_current_db_revision(engine) == _PREVIOUS
        assert _old_index_visible(engine)
    finally:
        new_index.create(engine)
