"""The beta events purge index re-key (46dcd45ae38a) on this engine.

Upgrade leads ``ix_beta_factory_events_purge`` with the stream, and downgrade
restores the day-led index. Each direction finishes when re-run after a failure
between its drop and its create, which MySQL has already committed, and after a
finished re-key whose version stamp was lost.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command, op
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from omnigent.db.beta_factory_models import SqlBetaFactoryEvent
from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.utils import (
    _build_alembic_config,
    _get_current_db_revision,
    get_or_create_engine,
)

_PREVIOUS = "3fd40a1aedd8"
_REVISION = "46dcd45ae38a"
_TABLE = "beta_factory_events"
_INDEX = "ix_beta_factory_events_purge"
_DAY_LED = ["day", "workspace_id", "project_id", "stream", "id"]
_STREAM_LED = ["stream", "day", "workspace_id", "project_id", "id"]

Step = Callable[[Any, str], None]


@pytest.fixture
def engine(db_uri: str) -> Iterator[Engine]:
    """This test's database, back at head afterwards for the tests that share it."""
    engine = get_or_create_engine(db_uri)
    yield engine
    _migrate(db_uri, engine, command.upgrade, "head")


def _migrate(db_uri: str, engine: Engine, step: Step, target: str) -> None:
    config = _build_alembic_config(db_uri)
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            _prepare_crdb_schema_transaction(connection, _crdb_server_version(engine))
        config.attributes["connection"] = connection
        step(config, target)
        connection.commit()


def _index_columns(engine: Engine) -> list[str] | None:
    for index in sa.inspect(engine).get_indexes(_TABLE):
        if index["name"] == _INDEX:
            assert not index["unique"]
            return list(index["column_names"])
    return None


def _stamp(engine: Engine, revision: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE alembic_version SET version_num = :revision"), {"revision": revision}
        )


def test_upgrade_leads_with_the_stream_and_downgrade_restores_the_day(
    db_uri: str, engine: Engine
) -> None:
    """Both directions re-key the index under the same name and keep every row."""
    events = SqlBetaFactoryEvent.__table__
    row = {
        "workspace_id": 7,
        "project_id": "a" * 32,
        "stream": 2,
        "day": 20_000,
        "id": "b" * 32,
        "payload": {"v": 1},
        "created_at": 1,
    }
    with engine.begin() as connection:
        connection.execute(events.insert(), row)

    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    assert (_index_columns(engine), _get_current_db_revision(engine)) == (_DAY_LED, _PREVIOUS)
    _migrate(db_uri, engine, command.upgrade, _REVISION)
    assert (_index_columns(engine), _get_current_db_revision(engine)) == (
        _STREAM_LED,
        _REVISION,
    )
    with engine.connect() as connection:
        assert [dict(found._mapping) for found in connection.execute(sa.select(events))] == [row]


@pytest.mark.parametrize(
    ("step", "start", "target", "before", "after"),
    [
        pytest.param(command.upgrade, _PREVIOUS, _REVISION, _DAY_LED, _STREAM_LED, id="upgrade"),
        pytest.param(
            command.downgrade, _REVISION, _PREVIOUS, _STREAM_LED, _DAY_LED, id="downgrade"
        ),
    ],
)
def test_a_rerun_finishes_the_rekey_after_a_partial_attempt(
    db_uri: str,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    step: Step,
    start: str,
    target: str,
    before: list[str],
    after: list[str],
) -> None:
    """A failed create can leave no index behind; a re-run creates it once."""
    _migrate(db_uri, engine, command.downgrade, _PREVIOUS)
    _migrate(db_uri, engine, command.upgrade, start)
    assert _index_columns(engine) == before

    def lose_the_connection(*args: object, **kwargs: object) -> None:
        raise OperationalError("CREATE INDEX", {}, RuntimeError("connection lost"))

    with monkeypatch.context() as patch:
        patch.setattr(op, "create_index", lose_the_connection)
        with pytest.raises(OperationalError):
            _migrate(db_uri, engine, step, target)
    # Only PostgreSQL rolls the drop back; the other engines commit it before the create.
    left_behind = before if engine.dialect.name == "postgresql" else None
    assert (_index_columns(engine), _get_current_db_revision(engine)) == (left_behind, start)

    _migrate(db_uri, engine, step, target)
    assert (_index_columns(engine), _get_current_db_revision(engine)) == (after, target)

    # A finished re-key whose stamp was lost re-runs without a second create.
    _stamp(engine, start)
    _migrate(db_uri, engine, step, target)
    assert (_index_columns(engine), _get_current_db_revision(engine)) == (after, target)
