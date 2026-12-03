"""Share the reentrant schema lock across migration tests and worker DDL."""

import tempfile
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from filelock import FileLock

# Reuse this instance so fixture bootstrap can nest inside the test protocol.
_CRDB_SCHEMA_LOCK = FileLock(Path(tempfile.gettempdir()) / "omnigent-crdb-schema-ddl.lock")


def schema_ddl_lock(dialect: str) -> AbstractContextManager:
    return _CRDB_SCHEMA_LOCK if dialect == "cockroachdb" else nullcontext()
