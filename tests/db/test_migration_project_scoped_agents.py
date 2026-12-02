"""The project-scoped agents migration (b6331f2646e7) and the model it must match.

Checks that ``agents.project_id`` is a nullable ``BINARY(16)`` with no default, that
the new owner/project index matches the model on every schema path, that the
upgrade keeps existing agent rows (as personal agents) and changes nothing else,
and that the downgrade keeps a project's agents as ordinary agents.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlAgent, Uuid16
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "84d572255c16"
_REVISION = "b6331f2646e7"
_INDEX = "ix_agents_owner_project_created"
_INDEX_COLUMNS = ["workspace_id", "kind", "created_by", "project_id", "created_at", "id"]
_SCHEMA_PATHS = [
    "migration",
    "metadata",
    pytest.param(
        "configured",
        marks=pytest.mark.skipif(
            not os.environ.get("OMNIGENT_TEST_DB_URI"), reason="needs a configured database"
        ),
    ),
]


@pytest.fixture
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the agents table from ORM metadata."""
    if request.param == "configured":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        SqlAgent.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.fixture
def previous_revision_engine(tmp_path: Path) -> Iterator[Engine]:
    """A scratch database migrated to the revision before this one.

    It gets its own database on a configured MySQL or PostgreSQL server, so the
    shared head-migrated worker database is never rewound; SQLite otherwise.
    """
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    admin = sa.create_engine(root_uri, isolation_level="AUTOCOMMIT") if root_uri else None
    if admin is not None and admin.dialect.name == "cockroachdb":
        admin.dispose()
        pytest.skip("CockroachDB builds new databases from metadata, not this migration chain")
    uri = f"sqlite:///{tmp_path / 'agents.db'}"
    name = f"agents_{uuid4().hex}"
    engine = None
    try:
        if admin is not None:
            with admin.connect() as conn:
                conn.execute(sa.text(f"CREATE DATABASE {name}"))
            uri = admin.url.set(database=name).render_as_string(hide_password=False)
        command.upgrade(_build_alembic_config(uri), _PREVIOUS)
        engine = sa.create_engine(uri)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        clear_engine_cache()
        if admin is not None:
            with admin.connect() as conn:
                conn.execute(sa.text(f"DROP DATABASE IF EXISTS {name}"))
            admin.dispose()


def _migrate(engine: Engine, step: Any, target: str) -> None:
    # Alembic opens its own connection, so PostgreSQL's CONCURRENTLY index build can
    # leave the transaction it needs to run outside of.
    engine.dispose()
    step(_build_alembic_config(engine.url.render_as_string(hide_password=False)), target)


def _schema(engine: Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    return {
        table: (
            [
                (column["name"], str(column["type"]), column["nullable"])
                for column in inspector.get_columns(table)
            ],
            sorted(
                (index["name"], tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table)
            ),
        )
        for table in inspector.get_table_names()
        if table != "alembic_version"
    }


def _insert_agent(engine: Engine, agent_id: bytes, **values: object) -> None:
    row = {
        "workspace_id": 0,
        "id": agent_id,
        "created_at": 1,
        "name": "reviewer",
        "bundle_location": "bundles/reviewer",
        "version": 1,
        "kind": 2,
        "created_by": "owner@example.com",
        **values,
    }
    agents = sa.Table("agents", sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(agents.insert().values(**row))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_project_id_and_index_at_head(db_engine: Engine) -> None:
    """``project_id`` is nullable with no default, and the index is non-unique and
    ends with the primary key for keyset pagination."""
    inspector = sa.inspect(db_engine)
    columns = {column["name"]: column for column in inspector.get_columns("agents")}
    assert columns["project_id"]["nullable"] is True
    assert columns["project_id"]["default"] is None
    indexes = {index["name"]: index for index in inspector.get_indexes("agents")}
    assert indexes[_INDEX]["column_names"] == _INDEX_COLUMNS
    assert not indexes[_INDEX]["unique"]
    column = SqlAgent.__table__.c.project_id
    assert column.type.compile(dialect=mysql.dialect()) == "BINARY(16)"
    assert column.nullable is True
    # The existing per-owner index stays for servers from before this revision.
    assert indexes["ix_agents_kind_owner_created"]["column_names"] == [
        "workspace_id",
        "kind",
        "created_by",
        "created_at",
        "id",
    ]


def test_upgrade_keeps_existing_agents_and_changes_only_the_new_column_and_index(
    previous_revision_engine: Engine,
) -> None:
    """Agents written before the revision become personal agents (``project_id``
    NULL), unchanged, and no other table, column or index changes."""
    engine = previous_revision_engine
    with Session(engine) as session:
        session.add(
            SqlAgent(
                workspace_id=0,
                id="01" * 16,
                created_at=1,
                name="reviewer",
                bundle_location="bundles/reviewer",
                version=1,
                kind=2,
                created_by="owner@example.com",
            )
        )
        session.commit()
        ordinary = session.get(SqlAgent, (0, "01" * 16))
        assert ordinary is not None and ordinary.name == "reviewer"
        assert "project_id" in sa.inspect(ordinary).unloaded
        with pytest.raises(sa.exc.InvalidRequestError, match="raiseload"):
            _ = ordinary.project_id
    _insert_agent(engine, b"\x02" * 16, name="builtin", kind=1, created_by=None)
    before = _schema(engine)

    _migrate(engine, command.upgrade, _REVISION)

    after = _schema(engine)
    assert {table: shape for table, shape in after.items() if table != "agents"} == {
        table: shape for table, shape in before.items() if table != "agents"
    }
    columns_before, indexes_before = before["agents"]
    columns_after, indexes_after = after["agents"]
    # The new column is appended, nullable, and every existing column is unchanged.
    assert columns_after[:-1] == columns_before
    assert (columns_after[-1][0], columns_after[-1][2]) == ("project_id", True)
    assert sorted(set(indexes_after) - set(indexes_before)) == [
        (_INDEX, tuple(_INDEX_COLUMNS), False)
    ]
    assert set(indexes_before) <= set(indexes_after)
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text("SELECT name, kind, created_by, project_id FROM agents ORDER BY name")
        ).all()
    assert [tuple(row) for row in rows] == [
        ("builtin", 1, None, None),
        ("reviewer", 2, "owner@example.com", None),
    ]


@pytest.mark.parametrize("leftover", ["column", "column_and_index", "invalid_index"])
def test_upgrade_completes_after_a_failed_attempt(
    previous_revision_engine: Engine, leftover: str
) -> None:
    """A retried upgrade skips the column, and the index, that an earlier attempt
    already made, and rebuilds an index a failed concurrent build left INVALID. On
    PostgreSQL the column commits before that build, so a failure leaves it behind."""
    engine = previous_revision_engine
    if leftover == "invalid_index" and engine.dialect.name != "postgresql":
        pytest.skip("only PostgreSQL builds indexes concurrently")
    _insert_agent(engine, b"\x05" * 16)
    column_type = Uuid16().compile(dialect=engine.dialect)
    with engine.begin() as conn:
        conn.execute(sa.text(f"ALTER TABLE agents ADD COLUMN project_id {column_type} NULL"))
        if leftover != "column":
            conn.execute(sa.text(f"CREATE INDEX {_INDEX} ON agents ({', '.join(_INDEX_COLUMNS)})"))
        if leftover == "invalid_index":
            conn.execute(
                sa.text(
                    "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _INDEX},
            )

    _migrate(engine, command.upgrade, _REVISION)

    columns = [c["name"] for c in sa.inspect(engine).get_columns("agents")]
    assert columns.count("project_id") == 1
    indexes = {i["name"]: i["column_names"] for i in sa.inspect(engine).get_indexes("agents")}
    assert indexes[_INDEX] == _INDEX_COLUMNS
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT project_id FROM agents")).scalar_one() is None
        revision = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
        if engine.dialect.name == "postgresql":
            assert conn.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": _INDEX},
            ).scalar_one()
    assert revision == _REVISION


def test_downgrade_keeps_project_agents_as_ordinary_agents(
    previous_revision_engine: Engine,
) -> None:
    engine = previous_revision_engine
    _migrate(engine, command.upgrade, _REVISION)
    _insert_agent(engine, b"\x03" * 16, project_id=b"\x04" * 16)

    _migrate(engine, command.downgrade, _PREVIOUS)

    assert "project_id" not in {c["name"] for c in sa.inspect(engine).get_columns("agents")}
    assert _INDEX not in {i["name"] for i in sa.inspect(engine).get_indexes("agents")}
    with engine.connect() as conn:
        row = conn.execute(sa.text("SELECT name, kind, created_by FROM agents")).one()
    assert tuple(row) == ("reviewer", 2, "owner@example.com")

    _migrate(engine, command.upgrade, _REVISION)
    assert _INDEX in {i["name"] for i in sa.inspect(engine).get_indexes("agents")}


def test_downgrade_retries_after_failed_version_stamp(
    previous_revision_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = previous_revision_engine
    _migrate(engine, command.upgrade, _REVISION)
    _insert_agent(engine, b"\x03" * 16, project_id=b"\x04" * 16)
    with monkeypatch.context() as patch:
        patch.setattr(
            HeadMaintainer,
            "update_to_step",
            Mock(side_effect=OperationalError("stamp", {}, RuntimeError("lost connection"))),
        )
        with pytest.raises(OperationalError):
            _migrate(engine, command.downgrade, _PREVIOUS)
    assert "_alembic_tmp_agents" not in sa.inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _REVISION
        )
        assert connection.execute(sa.text("SELECT name FROM agents")).scalar_one() == "reviewer"
    _migrate(engine, command.downgrade, _PREVIOUS)
    assert "project_id" not in {
        column["name"] for column in sa.inspect(engine).get_columns("agents")
    }
    assert not sa.inspect(engine).has_index("agents", _INDEX)
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _PREVIOUS
        )
        assert connection.execute(sa.text("SELECT name FROM agents")).scalar_one() == "reviewer"
