"""Record the SQL statements a block runs, to prove a gated-off path runs none."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine


@contextmanager
def recorded_statements(
    db_uri: str | None = None, *, engines: Sequence[sa.Engine] = ()
) -> Iterator[list[str]]:
    """Record the shared database and any explicitly supplied independent pools."""
    statements: list[str] = []
    selected = list(dict.fromkeys([*engines, *([get_or_create_engine(db_uri)] if db_uri else [])]))
    if not selected:
        raise ValueError("a database URI or an engine is required")

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", record)
