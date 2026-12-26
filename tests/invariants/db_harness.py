"""Measure store queries on SQLite and state scale, cursor and dialect contracts.

A contract names one store operation, the rows it must return, and the rows it
must not pay for. The runners here seed both, measure the operation, and fail
when its cost grows with rows the operation does not return.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql, postgresql, sqlite

from omnigent.db.db_models import ConversationBase, OmnigentBase

DIALECTS: dict[str, Callable[[], sa.Dialect]] = {
    "sqlite": sqlite.dialect,
    "postgresql": postgresql.dialect,
    "mysql": mysql.dialect,
}
_LEADING_COMMENTS = re.compile(r"\A(?:\s*/\*.*?\*/)*\s*", re.DOTALL)
_SCAN = re.compile(r"\ASCAN (?:TABLE )?(\w+)")
_INDEXED = ("USING INDEX", "USING COVERING INDEX", "USING INTEGER PRIMARY KEY")


def store_table_names() -> frozenset[str]:
    """Names of every table the stores map, so plan checks ignore subquery aliases."""
    return frozenset(ConversationBase.metadata.tables) | frozenset(OmnigentBase.metadata.tables)


def is_select(statement: str) -> bool:
    """Whether *statement* reads rows, ignoring leading SQL comments."""
    head = _LEADING_COMMENTS.sub("", statement, count=1)[:6].upper()
    return head.startswith(("SELECT", "WITH"))


def full_table_scans(plans: Iterable[str], tables: Iterable[str] | None = None) -> list[str]:
    """Plan rows that walk a whole table without an index.

    :param plans: ``EXPLAIN QUERY PLAN`` detail strings,
        e.g. ``["SEARCH preferences USING INDEX ..."]``.
    :param tables: Table names to check; defaults to every store table, so a
        ``SCAN`` of a subquery or co-routine is not reported.
    """
    known = store_table_names() if tables is None else frozenset(tables)
    found = []
    for detail in plans:
        scanned = _SCAN.match(detail)
        if scanned is None or scanned[1] not in known:
            continue
        if not any(marker in detail for marker in _INDEXED):
            found.append(detail)
    return found


@dataclass
class SqliteMeasurement:
    """What one operation cost on SQLite.

    :param statements: Every statement the operation executed, in order.
    :param select_count: How many of them were reads.
    :param vm_steps: SQLite virtual-machine instructions the operation ran.
    :param plans: ``EXPLAIN QUERY PLAN`` detail of each read, in order.
    :param result: What the operation returned.
    """

    statements: list[str]
    select_count: int
    vm_steps: int
    plans: list[str]
    result: Any


def require_sqlite(engines: Sequence[sa.Engine]) -> None:
    """Skip the test when it runs against a database that is not SQLite."""
    for engine in engines:
        if engine.dialect.name != "sqlite":
            pytest.skip(f"SQLite VM-step and plan checks do not apply to {engine.dialect.name}")


def measure_sqlite_operation(
    engines: sa.Engine | Sequence[sa.Engine], fn: Callable[[], Any]
) -> SqliteMeasurement:
    """Run *fn* and record its statements, query plans and VM steps.

    :param engines: The engine, or engines, whose connections *fn* uses.
    :param fn: The store operation to measure, e.g.
        ``lambda: store.read(user_id="alice", limit=2)``.
    :returns: The measurement, with *fn*'s return value in ``result``.
    """
    selected = [engines] if isinstance(engines, sa.Engine) else list(dict.fromkeys(engines))
    if not selected:
        raise ValueError("at least one engine is required")
    require_sqlite(selected)
    statements: list[str] = []
    plans: list[str] = []
    raw_connections: dict[int, Any] = {}
    steps = 0
    explaining = False

    def progress() -> int:
        nonlocal steps
        if not explaining:
            steps += 1
        return 0

    def capture(
        connection: sa.Connection,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal explaining
        if explaining:
            return
        statements.append(statement)
        raw = connection.connection.driver_connection
        if id(raw) not in raw_connections:
            raw_connections[id(raw)] = raw
            raw.set_progress_handler(progress, 1)
        if is_select(statement):
            explaining = True
            try:
                rows = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
                plans.extend(str(row[-1]) for row in rows)
            finally:
                explaining = False

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        result = fn()
    finally:
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", capture)
        for raw in raw_connections.values():
            raw.set_progress_handler(None, 0)
    return SqliteMeasurement(
        statements=statements,
        select_count=sum(1 for statement in statements if is_select(statement)),
        vm_steps=steps,
        plans=plans,
        result=result,
    )


def insert_row_copies(
    engine: sa.Engine,
    table: sa.Table,
    template: sa.ColumnElement[bool],
    overrides: Iterable[Mapping[str, Any]],
) -> None:
    """Bulk-insert copies of one existing row, each with some columns replaced.

    Copying a row the store wrote keeps every column valid without restating
    the schema, and one statement seeds thousands of rows quickly.

    :param engine: The engine holding *table*.
    :param table: The table to seed, e.g. ``SqlInboxItem.__table__``.
    :param template: Predicate matching exactly one existing row.
    :param overrides: One mapping of replaced columns per new row,
        e.g. ``{"id": uuid.uuid4().hex, "user_id": "bob"}``.
    """
    with engine.begin() as connection:
        base = dict(connection.execute(sa.select(table).where(template)).mappings().one())
        rows = [{**base, **override} for override in overrides]
        if rows:
            connection.execute(sa.insert(table), rows)


def _store_engines(store: Any) -> list[sa.Engine]:
    return [store._engine]


@dataclass(frozen=True)
class DbScaleContract:
    """One store read whose cost must not grow with rows it does not return.

    :param name: Test ID, e.g. ``"inbox.list_for_user"``.
    :param setup_store: Builds the store from a database URI.
    :param seed_target: Writes the rows the operation must return.
    :param seed_noise: Writes ``count`` rows the operation must not return,
        numbered from ``start`` so repeated calls never collide.
    :param operation: The read under test.
    :param max_selects: Most reads one call may run, at either size.
    :param max_vm_step_growth: Most extra VM steps the large run may take.
    :param forbidden_plan_substrings: Text no plan row may contain.
    :param required_plan_substrings: Text some plan row must contain.
    :param engines: The engines the operation reads through.
    :param plan_tables: Tables whose unindexed scans fail the contract;
        ``None`` means every table the stores map.
    :param small_noise: Noise rows present for the baseline run.
    :param large_noise: Noise rows present for the scaled run.
    """

    name: str
    setup_store: Callable[[str], Any]
    seed_target: Callable[[Any], None]
    seed_noise: Callable[[Any, int, int], None]
    operation: Callable[[Any], Any]
    max_selects: int
    max_vm_step_growth: int
    forbidden_plan_substrings: tuple[str, ...] = ()
    required_plan_substrings: tuple[str, ...] = ()
    engines: Callable[[Any], Sequence[sa.Engine]] = _store_engines
    plan_tables: tuple[str, ...] | None = None
    small_noise: int = 50
    large_noise: int = 1500


@dataclass(frozen=True)
class ScaleOutcome:
    """Both measurements of a scale contract, for reporting."""

    baseline: SqliteMeasurement
    scaled: SqliteMeasurement

    @property
    def vm_step_growth(self) -> int:
        """Extra VM steps the scaled run took."""
        return self.scaled.vm_steps - self.baseline.vm_steps


def scale_violations(contract: DbScaleContract, outcome: ScaleOutcome) -> list[str]:
    """Describe every way *outcome* breaks *contract*; empty when it holds."""
    baseline, scaled = outcome.baseline, outcome.scaled
    problems = []
    if not baseline.result:
        problems.append("the baseline returned nothing, so the contract checks no rows")
    if scaled.result != baseline.result:
        problems.append("the result changed when unrelated rows were added")
    for label, run in (("baseline", baseline), ("scaled", scaled)):
        if run.select_count > contract.max_selects:
            problems.append(
                f"{label} ran {run.select_count} reads, more than {contract.max_selects}"
            )
        if run.vm_steps == 0:
            problems.append(f"{label} recorded no VM steps; the wrong engine was measured")
        problems.extend(
            f"{label} full table scan: {scan}"
            for scan in full_table_scans(run.plans, contract.plan_tables)
        )
        problems.extend(
            f"{label} plan contains forbidden {text!r}"
            for text in contract.forbidden_plan_substrings
            if any(text in detail for detail in run.plans)
        )
        problems.extend(
            f"{label} plan lacks required {text!r}"
            for text in contract.required_plan_substrings
            if not any(text in detail for detail in run.plans)
        )
    if outcome.vm_step_growth > contract.max_vm_step_growth:
        problems.append(
            f"VM steps grew by {outcome.vm_step_growth} ({baseline.vm_steps} -> "
            f"{scaled.vm_steps}) for {contract.large_noise - contract.small_noise} more "
            f"unrelated rows; the budget is {contract.max_vm_step_growth}"
        )
    return problems


def run_scale_contract(contract: DbScaleContract, db_uri: str) -> ScaleOutcome:
    """Measure *contract*'s operation with few and with many unrelated rows."""
    store = contract.setup_store(db_uri)
    engines = contract.engines(store)
    require_sqlite(engines)
    contract.seed_target(store)
    contract.seed_noise(store, 0, contract.small_noise)
    # One unmeasured call loads the schema on the connection, which costs VM steps once.
    contract.operation(store)
    baseline = measure_sqlite_operation(engines, lambda: contract.operation(store))
    contract.seed_noise(store, contract.small_noise, contract.large_noise - contract.small_noise)
    scaled = measure_sqlite_operation(engines, lambda: contract.operation(store))
    return ScaleOutcome(baseline=baseline, scaled=scaled)


def assert_scale_contract(contract: DbScaleContract, db_uri: str) -> ScaleOutcome:
    """Run *contract* and fail with every violation and both plans."""
    outcome = run_scale_contract(contract, db_uri)
    problems = scale_violations(contract, outcome)
    assert not problems, "\n".join(
        [
            f"{contract.name}:",
            *problems,
            "baseline plan:",
            *outcome.baseline.plans,
            "scaled plan:",
            *outcome.scaled.plans,
        ]
    )
    return outcome


Page = tuple[Sequence[Hashable], Any]


@dataclass(frozen=True)
class CursorPaginationContract:
    """One paged read that must return every row once, in order, at any page size.

    :param name: Test ID, e.g. ``"workflow.list_page"``.
    :param setup_store: Builds the store from a database URI.
    :param seed: Writes the rows and returns their keys. With
        ``seed_is_ordered`` the keys are in the order the read must return.
    :param full_list: Reads every key in one call, the reference order.
    :param fetch_page: Reads one page; ``(store, cursor, page_size)`` returns
        ``(keys, next_cursor)``, with ``None`` as the first and the final cursor.
    :param fetch_page_backward: The same walk in the opposite direction, for
        reads that support it; it must return the reference order reversed.
    :param seed_is_ordered: Whether ``seed`` states the expected order.
    :param page_sizes: Page sizes to walk with.
    """

    name: str
    setup_store: Callable[[str], Any]
    seed: Callable[[Any], Sequence[Hashable]]
    full_list: Callable[[Any], Sequence[Hashable]]
    fetch_page: Callable[[Any, Any, int], Page]
    fetch_page_backward: Callable[[Any, Any, int], Page] | None = None
    seed_is_ordered: bool = True
    page_sizes: tuple[int, ...] = (1, 2, 3)


def walk_pages(
    fetch_page: Callable[[Any, int], Page], page_size: int, *, expected_rows: int
) -> list[Hashable]:
    """Follow cursors from the first page to the end and return every key read.

    :param fetch_page: ``(cursor, page_size)`` returning ``(keys, next_cursor)``.
    :param page_size: Rows requested per page, e.g. ``2``.
    :param expected_rows: Rows the walk should find; bounds the page count so a
        cursor that never ends fails instead of looping.
    """
    keys: list[Hashable] = []
    cursor = None
    for _ in range(expected_rows + 2):
        page, cursor = fetch_page(cursor, page_size)
        assert len(page) <= page_size, f"page of {len(page)} rows exceeds limit {page_size}"
        keys.extend(page)
        if cursor is None:
            return keys
        assert page, "an empty page returned a cursor to continue from"
    raise AssertionError(f"pagination did not end after {expected_rows + 2} pages: {keys}")


def assert_cursor_pagination_equivalence(
    contract: CursorPaginationContract, db_uri: str
) -> list[Hashable]:
    """Check that paging *contract*'s read equals reading it whole.

    :returns: The reference order, for further assertions.
    """
    store = contract.setup_store(db_uri)
    seeded = list(contract.seed(store))
    reference = list(contract.full_list(store))
    assert len(set(reference)) == len(reference), f"{contract.name}: duplicate rows {reference}"
    if contract.seed_is_ordered:
        assert reference == seeded, f"{contract.name}: full read is out of order"
    else:
        assert sorted(reference, key=repr) == sorted(seeded, key=repr), (
            f"{contract.name}: full read returned different rows"
        )
    directions = [("forward", contract.fetch_page, reference)]
    if contract.fetch_page_backward is not None:
        directions.append(("backward", contract.fetch_page_backward, reference[::-1]))
    for direction, fetch, expected in directions:
        for page_size in contract.page_sizes:
            walked = walk_pages(
                lambda cursor, size, fetch=fetch: fetch(store, cursor, size),
                page_size,
                expected_rows=len(expected),
            )
            label = f"{contract.name} {direction} page_size={page_size}"
            assert len(set(walked)) == len(walked), f"{label}: duplicates in {walked}"
            assert walked == expected, f"{label}: skipped or reordered rows"
    return reference


def compile_for_dialects(
    stmt: Any, dialects: Sequence[str] = ("sqlite", "postgresql", "mysql")
) -> dict[str, str]:
    """Compile *stmt* offline for each dialect and return the SQL text.

    :param stmt: A SQLAlchemy statement or DDL element,
        e.g. ``select(SqlWorkflow.id)`` or ``CreateTable(SqlWorkflow.__table__)``.
    :param dialects: Dialect names from :data:`DIALECTS`.
    :returns: SQL by dialect name, e.g. ``{"mysql": "SELECT ..."}``.
    """
    return {name: str(stmt.compile(dialect=DIALECTS[name]())) for name in dialects}


def boolean_predicates(sql: str, column: str) -> list[str]:
    """Return how *sql* tests boolean *column*, e.g. ``["= false"]`` or ``["IS false"]``.

    :param sql: Compiled SQL text.
    :param column: Column name without its table, e.g. ``"archived"``.
    """
    pattern = rf"\b{re.escape(column)}`?\s+(=|!=|IS NOT|IS)\s+(true|false|[01]|%s|\?|%\(\w+\)s)"
    return [f"{operator} {operand}" for operator, operand in re.findall(pattern, sql, re.I)]


@dataclass
class CapturedStatements:
    """Statements an operation executed, kept as SQLAlchemy constructs."""

    statements: list[Any] = field(default_factory=list)

    def selects_from(self, table: str) -> list[Any]:
        """The captured reads whose ``FROM`` includes *table*."""
        return [
            statement
            for statement in self.statements
            if isinstance(statement, sa.sql.Select)
            and table in {source.name for source in statement.get_final_froms()}
        ]


def capture_statements(
    engines: sa.Engine | Sequence[sa.Engine], fn: Callable[[], Any]
) -> CapturedStatements:
    """Run *fn* and keep each statement construct it executed, for recompiling.

    Works on any database, because it reads the construct, not its SQL text.
    """
    selected = [engines] if isinstance(engines, sa.Engine) else list(dict.fromkeys(engines))
    captured = CapturedStatements()

    def capture(
        _connection: Any,
        _cursor: Any,
        _statement: str,
        _parameters: Any,
        context: Any,
        _executemany: bool,
    ) -> None:
        if context is not None and context.compiled is not None:
            captured.statements.append(context.compiled.statement)

    for engine in selected:
        sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        fn()
    finally:
        for engine in selected:
            sa.event.remove(engine, "before_cursor_execute", capture)
    return captured
