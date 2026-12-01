"""Record the SQL statements a block runs, to prove a gated-off path runs none."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine


@contextmanager
def recorded_statements(db_uri: str) -> Iterator[list[str]]:
    """The statements the shared engine for *db_uri* runs inside the ``with`` block."""
    statements: list[str] = []
    engine = get_or_create_engine(db_uri)

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
