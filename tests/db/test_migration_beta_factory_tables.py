"""The beta Factory tables migration (086cb9e32408) and the models it must match.

Checks both schema paths (the migration and the ORM metadata) for each table's
columns, primary key and indexes, that there are no foreign keys or SQL
defaults, the MySQL column types, the SQLite-family bounds, that the tables are
on the shared metadata, that only the beta package imports their models, and
that the downgrade drops exactly these tables.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

import omnigent
from omnigent.db import OmnigentBase
from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "d708d1f74e10"
_REVISION = "086cb9e32408"
_MODELS = (SqlBetaFactoryDoc, SqlBetaFactoryEvent, SqlBetaFactoryQueue)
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

# Each table's columns in order, as (name, MySQL type, nullable).
_COLUMNS: dict[str, list[tuple[str, str, bool]]] = {
    "beta_factory_docs": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("kind", "SMALLINT", False),
        ("doc_key", "VARBINARY(128)", False),
        ("payload", "VARBINARY(16383)", False),
        ("updated_at", "BIGINT", False),
        ("expires_day", "INTEGER", True),
    ],
    "beta_factory_events": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("stream", "SMALLINT", False),
        ("day", "INTEGER", False),
        ("id", "BINARY(16)", False),
        ("payload", "VARBINARY(4096)", False),
        ("created_at", "BIGINT", False),
    ],
    "beta_factory_queue": [
        ("workspace_id", "BIGINT", False),
        ("queue", "SMALLINT", False),
        ("id", "BINARY(16)", False),
        ("project_id", "BINARY(16)", False),
        ("due_at", "BIGINT", False),
        ("lease_until", "BIGINT", True),
        ("attempts", "SMALLINT", False),
        ("payload", "VARBINARY(8192)", False),
        ("created_at", "BIGINT", False),
    ],
}
_PRIMARY_KEYS = {
    "beta_factory_docs": ["workspace_id", "project_id", "kind", "doc_key"],
    "beta_factory_events": ["workspace_id", "project_id", "stream", "day", "id"],
    "beta_factory_queue": ["workspace_id", "queue", "id"],
}
# Every secondary index; all are non-unique.
_INDEXES = {
    "beta_factory_docs": {
        "ix_beta_factory_docs_oldest": [
            "workspace_id",
            "project_id",
            "kind",
            "updated_at",
            "doc_key",
        ],
        "ix_beta_factory_docs_expiry": [
            "expires_day",
            "workspace_id",
            "project_id",
            "kind",
            "doc_key",
        ],
    },
    "beta_factory_events": {
        "ix_beta_factory_events_purge": ["day", "workspace_id", "project_id", "stream", "id"],
        "ix_beta_factory_events_purge_by_stream": [
            "stream",
            "day",
            "workspace_id",
            "project_id",
            "id",
        ],
    },
    "beta_factory_queue": {
        "ix_beta_factory_queue_due": ["workspace_id", "queue", "due_at", "id"],
    },
}


@pytest.fixture
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the three tables from ORM metadata."""
    if request.param == "configured":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        for model in _MODELS:
            model.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("table", list(_COLUMNS))
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_columns_keys_and_indexes(db_engine: Engine, table: str) -> None:
    """Columns in order with their nullability and no SQL defaults, the owner-first
    primary key, exactly the named non-unique indexes, and no foreign keys."""
    inspector = sa.inspect(db_engine)
    columns = inspector.get_columns(table)
    assert [(column["name"], column["nullable"]) for column in columns] == [
        (name, nullable) for name, _, nullable in _COLUMNS[table]
    ]
    assert all(column["default"] is None for column in columns)
    assert inspector.get_pk_constraint(table)["constrained_columns"] == _PRIMARY_KEYS[table]
    indexes = {index["name"]: index for index in inspector.get_indexes(table)}
    assert {name: index["column_names"] for name, index in indexes.items()} == _INDEXES[table]
    assert not any(index["unique"] for index in indexes.values())
    assert inspector.get_foreign_keys(table) == []


@pytest.mark.parametrize("model", _MODELS, ids=lambda model: model.__tablename__)
def test_mysql_column_types(model: Any) -> None:
    """On MySQL, IDs are BINARY(16) and payloads VARBINARY of their cap, never a BLOB."""
    dialect = mysql.dialect()
    table = model.__table__
    assert [
        (column.name, column.type.compile(dialect=dialect), column.nullable)
        for column in table.columns
    ] == _COLUMNS[table.name]


def test_tables_are_on_the_shared_metadata() -> None:
    """Importing ``omnigent.db`` registers the tables, so schema builds from metadata
    (the CockroachDB bootstrap) create them as the migration does."""
    assert set(_COLUMNS) <= set(OmnigentBase.metadata.tables)


def _imported_modules(path: Path, package_root: Path) -> set[str]:
    """Every module a file imports, with relative imports resolved to absolute names."""
    parts = path.relative_to(package_root.parent).with_suffix("").parts
    # A module's package, or an ``__init__``'s own package; relative imports start there.
    package = parts[:-1]
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base_parts = package[: len(package) - node.level + 1] if node.level else ()
            base = ".".join((*base_parts, *(node.module or "").split("."))).strip(".")
            modules.add(base)
            modules.update(f"{base}.{alias.name}" for alias in node.names)
    return modules


def test_only_the_beta_package_imports_the_models() -> None:
    """Core code never touches beta tables: apart from the registration import in
    ``omnigent.db``, only ``omnigent.factory.beta`` may import their models."""
    target = "omnigent.db.beta_factory_models"
    package_root = Path(omnigent.__file__).parent
    allowed = {package_root / "db" / "__init__.py", package_root / "db" / "beta_factory_models.py"}
    beta_package = package_root / "factory" / "beta"
    importers = {
        path.relative_to(package_root)
        for path in package_root.rglob("*.py")
        if path not in allowed
        and beta_package not in path.parents
        and any(
            module == target or module.startswith(f"{target}.")
            for module in _imported_modules(path, package_root)
        )
    }
    assert importers == set()


def test_the_boundary_check_sees_every_import_form(tmp_path: Path) -> None:
    """Absolute, from-package and relative imports of the models all count."""
    package_root = tmp_path / "omnigent"
    for relative, source in {
        "server/a.py": "import omnigent.db.beta_factory_models\n",
        "server/b.py": "from omnigent.db import beta_factory_models\n",
        "server/c.py": "from omnigent.db.beta_factory_models import SqlBetaFactoryDoc\n",
        "db/d.py": "from . import beta_factory_models\n",
        "db/e.py": "from .beta_factory_models import SqlBetaFactoryDoc\n",
        "server/f.py": "from ..db import beta_factory_models\n",
        "server/clean.py": "from omnigent.db import db_models\n",
    }.items():
        path = package_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        found = "omnigent.db.beta_factory_models" in _imported_modules(path, package_root)
        assert found is (relative != "server/clean.py"), relative


def _check_constraints(engine: Engine) -> dict[str, set[tuple[str, str]]]:
    inspector = sa.inspect(engine)
    return {
        table: {
            (check["name"], " ".join(check["sqltext"].split()))
            for check in inspector.get_check_constraints(table)
        }
        for table in _COLUMNS
    }


def test_sqlite_bounds_match_between_migration_and_metadata(tmp_path: Path) -> None:
    """The migration and the models create the same SQLite-family CHECKs, one or
    more for every column."""
    migrated = get_or_create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    created = sa.create_engine(f"sqlite:///{tmp_path / 'created.db'}")
    for model in _MODELS:
        model.__table__.create(created)
    try:
        migrated_checks = _check_constraints(migrated)
        assert migrated_checks == _check_constraints(created)
        for table, columns in _COLUMNS.items():
            bounded = {
                name.removeprefix(f"ck_{table}_").rsplit("_", 1)[0]
                for name, _ in migrated_checks[table]
            }
            assert bounded == {name for name, _, _ in columns}
    finally:
        created.dispose()
        migrated.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_doc_rows_are_unique_and_bounded(db_engine: Engine) -> None:
    """One document per (project, kind, key), and values over their declared bounds
    are refused. PostgreSQL and CockroachDB binary types have no length, so there the
    application's write check is the binary bound."""
    docs = sa.Table("beta_factory_docs", sa.MetaData(), autoload_with=db_engine)

    def doc(**values: object) -> sa.Insert:
        row = {"workspace_id": 1, "project_id": b"p" * 16, "kind": 1, "doc_key": b"key"}
        return docs.insert().values(
            **{**row, "payload": b"{}", "updated_at": 1, "expires_day": None, **values}
        )

    with db_engine.begin() as conn:
        conn.execute(doc())
        conn.execute(doc(kind=2))
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(doc(payload=b"[]"))
    oversized_values: list[dict[str, object]] = [{"expires_day": "not-a-number"}]
    if db_engine.dialect.name not in ("postgresql", "cockroachdb"):
        oversized_values += [{"doc_key": b"k" * 129}, {"payload": b"x" * 16_384}]
    for oversized in oversized_values:
        with pytest.raises(DBAPIError), db_engine.begin() as conn:
            conn.execute(doc(**{"doc_key": b"other", **oversized}))


def _table_names(engine: Engine) -> set[str]:
    return set(sa.inspect(engine).get_table_names())


def test_downgrade_drops_only_the_beta_tables_and_upgrade_restores_them(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'beta.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)

    def migrate(step: Any, target: str) -> None:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            step(config, target)

    migrate(command.downgrade, _REVISION)
    with_tables = _table_names(engine)
    migrate(command.downgrade, _PREVIOUS)
    assert with_tables - _table_names(engine) == set(_COLUMNS)
    migrate(command.upgrade, _REVISION)
    assert _table_names(engine) == with_tables

    engine.dispose()
    clear_engine_cache()
