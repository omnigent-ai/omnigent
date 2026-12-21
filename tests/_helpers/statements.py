"""Record the SQL statements a block runs, to prove a gated-off path runs none."""

from __future__ import annotations

import contextvars
import json
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine

# Set inside a recording block; to_thread and tasks started there inherit it.
_RECORDING_BLOCK: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "recording_block", default=None
)


def is_write_statement(statement: str) -> bool:
    """Classify DDL and DML, including CTE writes, without reading comments or literals."""
    sql = re.sub(
        r"--[^\r\n]*|/\*.*?\*/|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`"
        r"|\$(?P<tag>[A-Za-z_]\w*|)\$.*?\$(?P=tag)\$",
        " ",
        statement,
        flags=re.DOTALL,
    )
    for part in sql.upper().split(";"):
        head = re.match(r"\s*([A-Z]+)\b", part)
        if head is None:
            continue
        if head[1] in {
            "CREATE",
            "ALTER",
            "DROP",
            "INSERT",
            "UPDATE",
            "DELETE",
            "MERGE",
            "REPLACE",
            "TRUNCATE",
        }:
            return True
        if head[1] == "WITH" and re.search(
            r"\b(INSERT|UPDATE|DELETE|MERGE)\b|\bREPLACE\s+INTO\b", part
        ):
            return True
    return False


@contextmanager
def recorded_statements(
    db_uri: str | None = None,
    *,
    engines: Sequence[sa.Engine | type[sa.Engine]] = (),
    path: Path | None = None,
    own_work_only: bool = False,
) -> Iterator[list[str]]:
    """Record selected pools, or Engine itself to include pools created in the block.

    When path is given, append each statement as JSON so a terminated process
    leaves its observations intact even if its outer context cannot return.
    With own_work_only, skip statements from tasks started before the block.
    """
    statements: list[str] = []
    block = object()
    selected = list(dict.fromkeys([*engines, *([get_or_create_engine(db_uri)] if db_uri else [])]))
    if not selected:
        raise ValueError("a database URI or an engine is required")
    if path is not None:
        path.write_text("")

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if own_work_only and _RECORDING_BLOCK.get() is not block:
            return
        statements.append(statement)
        if path is not None:
            with path.open("a") as output:
                output.write(json.dumps(statement) + "\n")

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", record)
    token = _RECORDING_BLOCK.set(block)
    try:
        yield statements
    finally:
        _RECORDING_BLOCK.reset(token)
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", record)
