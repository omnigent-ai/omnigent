"""Connections and scratch databases for Alembic migration tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from sqlalchemy.engine import Engine

from omnigent.db.utils import _build_alembic_config


@contextmanager
def migration_connection(engine: Engine) -> Iterator[sa.Connection]:
    """Let Alembic commit each revision so catalog reads don't span unrelated schema changes."""
    with engine.connect() as connection:
        if engine.dialect.name == "cockroachdb":
            connection.execution_options(isolation_level="SERIALIZABLE")
        yield connection
        # A final revision that commits internally can leave its version stamp uncommitted.
        if connection.in_transaction():
            connection.commit()


@contextmanager
def scratch_migration_engine(
    sqlite_path: Path, revision: str, *, root_uri: str | None
) -> Iterator[Engine]:
    """Create, migrate and dispose an uncached SQLite, PostgreSQL or MySQL database."""
    admin = sa.create_engine(root_uri, isolation_level="AUTOCOMMIT") if root_uri else None
    uri = f"sqlite:///{sqlite_path}"
    name = f"migration_{uuid4().hex}"
    engine = None
    database_created = False
    try:
        if admin is not None:
            quoted = admin.dialect.identifier_preparer.quote(name)
            with admin.connect() as conn:
                conn.execute(sa.text(f"CREATE DATABASE {quoted}"))
            database_created = True
            uri = admin.url.set(database=name).render_as_string(hide_password=False)
        engine = sa.create_engine(uri)
        command.upgrade(_build_alembic_config(uri), revision)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if admin is not None:
            try:
                if database_created:
                    with admin.connect() as conn:
                        conn.execute(sa.text(f"DROP DATABASE {quoted}"))
            finally:
                admin.dispose()
