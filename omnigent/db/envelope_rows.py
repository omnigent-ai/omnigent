"""Batch envelope reads and writes without invoking column codecs twice."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from typing import Any, TypeVar

from sqlalchemy import LargeBinary, inspect, select, type_coerce
from sqlalchemy.orm import Session, defer
from sqlalchemy.orm.attributes import set_committed_value

from omnigent.db.db_models import current_workspace_id
from omnigent.db.envelope import (
    EnvelopeDecodeError,
    EnvelopedJSON,
    EnvelopedText,
    EnvelopeWorkspaceError,
    open_envelope_values,
    seal_envelope_values,
)

_Row = TypeVar("_Row")
_logger = logging.getLogger(__name__)
UNREADABLE_ROWS: Counter[str] = Counter()


def record_unreadable_row(model: type[Any], identity: tuple[Any, ...] | None) -> None:
    """Record a blocking row decode failure without exposing stored content."""
    mapper = inspect(model)
    assert mapper is not None
    table = mapper.local_table.name
    UNREADABLE_ROWS[table] += 1
    _logger.error("Unreadable stored content in %s at %s", table, identity)


def _columns(model: type[Any]) -> list[Any]:
    return [
        prop
        for prop in inspect(model).column_attrs
        if isinstance(prop.columns[0].type, EnvelopedJSON | EnvelopedText)
    ]


def envelope_row_query(statement: Any, model: type[Any]) -> Any:
    """Keep the query's predicates and locks, selecting envelope bytes raw."""
    columns = _columns(model)
    return statement.options(*(defer(getattr(model, prop.key)) for prop in columns)).add_columns(
        *(type_coerce(getattr(model, prop.key), LargeBinary) for prop in columns)
    )


def open_envelope_rows(results: Sequence[Any], model: type[_Row]) -> list[_Row]:
    """Open one result page per domain and reject wrong-workspace or damaged rows."""
    rows, _ = open_envelope_rows_with_values(results, model, [])
    return rows


def open_envelope_rows_with_values(
    results: Sequence[Any],
    model: type[_Row],
    extra_values: Sequence[tuple[bytes | memoryview, EnvelopedJSON | EnvelopedText]],
) -> tuple[list[_Row], list[Any | EnvelopeDecodeError]]:
    """Open rows and related view values in one call; retain extra damage slots."""
    workspace = current_workspace_id()
    columns = _columns(model)
    targets: list[tuple[Any, str]] = []
    values: list[Any] = []
    rows = []
    for result in results:
        row = result[0]
        if row.workspace_id != workspace:
            raise EnvelopeWorkspaceError("envelope row is outside the current workspace")
        rows.append(row)
        for prop, stored in zip(columns, result[1:], strict=True):
            if stored is None:
                set_committed_value(row, prop.key, None)
            else:
                targets.append((row, prop.key))
                values.append((stored, prop.columns[0].type))
    decoded = open_envelope_values(workspace, [*values, *extra_values])
    for (row, name), value in zip(targets, decoded[: len(values)], strict=True):
        if isinstance(value, EnvelopeDecodeError):
            record_unreadable_row(model, inspect(row).identity)
            raise value
        set_committed_value(row, name, value)
    return rows, decoded[len(values) :]


def select_envelope_rows(session: Session, statement: Any, model: type[_Row]) -> list[_Row]:
    """Execute a bounded or keyed ORM read and open its envelopes as one page."""
    return open_envelope_rows(list(session.execute(envelope_row_query(statement, model))), model)


def get_envelope_row(
    session: Session, model: type[_Row], key: tuple[Any, ...], *, with_for_update: bool = False
) -> _Row | None:
    """Read one row by its complete primary key, optionally holding its write lock."""
    mapper = inspect(model)
    assert mapper is not None
    statement = select(model).where(
        *(column == value for column, value in zip(mapper.primary_key, key, strict=True))
    )
    if with_for_update:
        statement = statement.with_for_update()
    rows = select_envelope_rows(session, statement, model)
    return rows[0] if rows else None


def flush_envelope_rows(session: Session) -> None:
    """Seal changed envelope fields before flushing; preserve decoded ORM values."""
    workspace = current_workspace_id()
    targets: list[tuple[Any, str, Any]] = []
    values: list[Any] = []
    for row in list(session.new) + list(session.dirty):
        state = inspect(row)
        columns = _columns(type(row))
        if not columns:
            continue
        row_workspace = getattr(row, "workspace_id", None)
        # New rows receive the current workspace through the model's insert default.
        if row_workspace is None and state.pending:
            row.workspace_id = workspace
        elif row_workspace != workspace:
            raise EnvelopeWorkspaceError("envelope row is outside the current workspace")
        for prop in columns:
            attribute = state.attrs[prop.key]
            if prop.key not in state.dict or (
                not state.pending and not attribute.history.has_changes()
            ):
                continue
            value = state.dict[prop.key]
            if value is not None:
                targets.append((row, prop.key, value))
                values.append((value, prop.columns[0].type))
    sealed = seal_envelope_values(workspace, values)
    for (row, name, _), value in zip(targets, sealed, strict=True):
        setattr(row, name, type_coerce(value, LargeBinary))
    session.flush()
    for row, name, value in targets:
        set_committed_value(row, name, value)
