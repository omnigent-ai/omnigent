"""Record the SQL statements a block runs, to prove a gated-off path runs none or pin a count."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine

# Connection setup and transaction boundaries, which vary by dialect and pool state.
_CONNECTION_CONTROLS = ("PRAGMA", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")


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
) -> Iterator[list[str]]:
    """Record selected pools, or Engine itself to include pools created in the block.

    When path is given, append each statement as JSON so a terminated process
    leaves its observations intact even if its outer context cannot return.
    """
    statements: list[str] = []
    if path is not None:
        path.write_text("")

    def record(statement: str) -> None:
        statements.append(statement)
        if path is not None:
            with path.open("a") as output:
                output.write(json.dumps(statement) + "\n")

    with _listening(db_uri, engines, record):
        yield statements


@contextmanager
def recorded_queries(
    db_uri: str | None = None, *, engines: Sequence[sa.Engine | type[sa.Engine]] = ()
) -> Iterator[list[str]]:
    """Record one entry per data statement, excluding connection and transaction controls.

    Each entry is the statement's semantic query name, or its SQL when it has none,
    so a count assertion can report which queries changed via ``Counter(entries)``.
    """
    queries: list[str] = []

    def record(statement: str) -> None:
        if not statement.lstrip().upper().startswith(_CONNECTION_CONTROLS):
            queries.append(current_query_name() or " ".join(statement.split()))

    with _listening(db_uri, engines, record):
        yield queries


@contextmanager
def _listening(
    db_uri: str | None,
    engines: Sequence[sa.Engine | type[sa.Engine]],
    record: Callable[[str], None],
) -> Iterator[None]:
    selected = list(dict.fromkeys([*engines, *([get_or_create_engine(db_uri)] if db_uri else [])]))
    if not selected:
        raise ValueError("a database URI or an engine is required")

    def listener(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        record(statement)

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", listener)
    try:
        yield
    finally:
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", listener)
