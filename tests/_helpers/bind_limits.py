"""Capture real SQL and parameters for D1 bind-limit checks."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, event

from omnigent.db.query_context import current_query_name


@dataclass
class BoundStatement:
    sql: str
    parameters: Any
    query: str | None


@contextmanager
def record_bound_statements(engines: Sequence[Engine]) -> Iterator[list[BoundStatement]]:
    """Record statements from the supplied engines, including connection setup."""
    statements: list[BoundStatement] = []

    def record(_conn: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
        statements.append(BoundStatement(sql, parameters, current_query_name()))

    engines = list(dict.fromkeys(engines))
    for engine in engines:
        event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", record)
