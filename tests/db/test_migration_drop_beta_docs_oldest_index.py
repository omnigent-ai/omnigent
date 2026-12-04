"""Removing the unused document index preserves data and supports retries."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic import command, op
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.utils import _build_alembic_config, _get_current_db_revision
from tests.db.test_migration_beta_events_purge_index import _migrate
from tests.db.test_migration_beta_events_purge_index import engine as engine

_PREVIOUS = "2f989bb985f7"
_REVISION = "d8f2a6c913b0"
_INDEX = "ix_beta_factory_docs_oldest"
_COLUMNS = ["workspace_id", "project_id", "kind", "updated_at", "doc_key"]
_EXPIRY = ["expires_day", "workspace_id", "project_id", "kind", "doc_key"]


def _assert_indexes(engine: Engine, *, oldest: bool) -> None:
    indexes = sa.inspect(engine).get_indexes("beta_factory_docs")
    expected = {"ix_beta_factory_docs_expiry": _EXPIRY}
    if oldest:
        expected[_INDEX] = _COLUMNS
    assert {index["name"]: index["column_names"] for index in indexes} == expected
    assert not any(index["unique"] for index in indexes)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("fail_before_stamp", [False, True])
def test_drop_index_preserves_documents_and_retries(
    db_uri: str,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
    fail_before_stamp: bool,
) -> None:
    docs = SqlBetaFactoryDoc.__table__
    row = {
        "workspace_id": 7,
        "project_id": "a" * 32,
        "kind": 3,
        "doc_key": b"session",
        "payload": {"v": 1},
        "updated_at": 42,
        "expires_day": None,
    }
    with engine.begin() as connection:
        connection.execute(docs.insert(), row)
    upgrading = direction == "upgrade"
    start, target = (_PREVIOUS, _REVISION) if upgrading else (_REVISION, _PREVIOUS)
    step = command.upgrade if upgrading else command.downgrade
    if upgrading:
        _migrate(db_uri, engine, command.downgrade, start)
    _assert_indexes(engine, oldest=upgrading)
    if fail_before_stamp:
        update_to_step = HeadMaintainer.update_to_step
        with monkeypatch.context() as patch:
            patch.setattr(
                HeadMaintainer,
                "update_to_step",
                Mock(side_effect=[OperationalError("stamp", {}, RuntimeError("lost connection"))]),
            )
            with pytest.raises(OperationalError):
                _migrate(db_uri, engine, step, target)
        assert HeadMaintainer.update_to_step is update_to_step
        assert _get_current_db_revision(engine) == start
        # These engines commit the DDL before the revision stamp is attempted.
        if engine.dialect.name in {"mysql", "cockroachdb"}:
            _assert_indexes(engine, oldest=not upgrading)
    _migrate(db_uri, engine, step, target)
    assert _get_current_db_revision(engine) == target
    _assert_indexes(engine, oldest=not upgrading)
    with engine.connect() as connection:
        assert [dict(item._mapping) for item in connection.execute(sa.select(docs))] == [row]


def test_downgrade_uses_frozen_index_definition(db_uri: str, engine: Engine) -> None:
    table = SqlBetaFactoryDoc.__table__
    extra = sa.Index("ix_beta_factory_docs_future_probe", table.c.updated_at)
    try:
        _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
        _assert_indexes(engine, oldest=True)
        _migrate(db_uri, engine, command.upgrade, _REVISION)
        _assert_indexes(engine, oldest=False)
    finally:
        table.indexes.remove(extra)


@pytest.mark.parametrize("interrupt_repair", [False, True])
def test_postgres_repairs_an_invalid_index_on_downgrade(
    db_uri: str, engine: Engine, monkeypatch: pytest.MonkeyPatch, interrupt_repair: bool
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL interrupted index repair")
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(:name)"
            ),
            {"name": _INDEX},
        )
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :revision"),
            {"revision": _REVISION},
        )
    if interrupt_repair:

        def fail_replacement(*args: object, **kwargs: object) -> None:
            assert not sa.inspect(op.get_bind()).has_index("beta_factory_docs", _INDEX)
            raise OperationalError("create index", {}, RuntimeError("lost connection"))

        with monkeypatch.context() as patch:
            patch.setattr(op, "create_index", fail_replacement)
            with pytest.raises(OperationalError):
                _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
        assert _get_current_db_revision(engine) == _REVISION
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    _assert_indexes(engine, oldest=True)
    with engine.connect() as connection:
        assert connection.execute(
            sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
            {"name": _INDEX},
        ).scalar_one()


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_postgres_migrates_inside_a_caller_owned_transaction(
    db_uri: str, engine: Engine, direction: str
) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL caller-owned migration transaction")
    upgrading = direction == "upgrade"
    if upgrading:
        _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    target = _REVISION if upgrading else _PREVIOUS
    config = _build_alembic_config(db_uri)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        (command.upgrade if upgrading else command.downgrade)(config, target)
        assert connection.execute(sa.select(sa.literal(1))).scalar_one() == 1
    assert _get_current_db_revision(engine) == target
    _assert_indexes(engine, oldest=not upgrading)
