"""Record the SQL statements a block runs, to prove a gated-off path runs none."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine


@contextmanager
def recorded_statements(
    db_uri: str | None = None,
    *,
    engines: Sequence[sa.Engine | type[sa.Engine]] = (),
    path: Path | None = None,
) -> Iterator[list[str]]:
    """Record selected pools, or Engine itself to include pools created in the block.

    When path is given, append each statement as JSON so a terminated process
    leaves its observations intact even if its outer context cannot return.
    """
    statements: list[str] = []
    selected = list(dict.fromkeys([*engines, *([get_or_create_engine(db_uri)] if db_uri else [])]))
    if not selected:
        raise ValueError("a database URI or an engine is required")
    if path is not None:
        path.write_text("")

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)
        if path is not None:
            with path.open("a") as output:
                output.write(json.dumps(statement) + "\n")

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", record)
