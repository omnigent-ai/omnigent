"""Record the SQL statements a block runs, to prove a gated-off path runs none."""

from __future__ import annotations

import contextvars
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import BinaryExpression, BindParameter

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


@contextmanager
def recorded_in_clause_sizes(
    db_uri: str | None = None,
    *,
    engines: Sequence[sa.Engine | type[sa.Engine]] = (),
) -> Iterator[list[int]]:
    """Record the bound-key count of SQLAlchemy ``IN`` and ``NOT IN`` expressions.

    Inspecting expanding bind values rather than rendered SQL placeholders keeps
    the count independent of the dialect's parameter style.
    """
    selected = list(dict.fromkeys([*engines, *([get_or_create_engine(db_uri)] if db_uri else [])]))
    if not selected:
        raise ValueError("a database URI or an engine is required")
    sizes: list[int] = []

    def record(
        _conn: sa.Connection,
        clauseelement: Any,
        multiparams: Any,
        params: Any,
        _execution_options: Any,
    ) -> None:
        parameter_sets = [params] if isinstance(params, Mapping) else list(multiparams or ())
        if not parameter_sets:
            parameter_sets = [{}]
        for expression in visitors.iterate(clauseelement):
            if not isinstance(expression, BinaryExpression) or expression.operator not in (
                operators.in_op,
                operators.not_in_op,
            ):
                continue
            bind = expression.right
            if not isinstance(bind, BindParameter):
                continue
            for parameter_set in parameter_sets:
                value = parameter_set.get(bind.key, bind.value)
                if isinstance(value, (list, tuple, set, frozenset)):
                    sizes.append(len(value))

    for engine in selected:
        sa.event.listen(engine, "before_execute", record)
    try:
        yield sizes
    finally:
        for engine in selected:
            sa.event.remove(engine, "before_execute", record)
