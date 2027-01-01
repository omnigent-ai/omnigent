"""Guard indexed Factory pages, keyset cursors and transaction budgets across databases.

These live with the store tests so the MySQL, PostgreSQL and CockroachDB lanes run them.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import (
    SqlProject,
    SqlProjectTicket,
    current_workspace_id,
    workspace_scope,
)
from omnigent.factory import ticket_store
from omnigent.factory.stages import STAGES_MAX
from omnigent.factory.ticket_store import (
    EventActor,
    Page,
    SqlAlchemyProjectTicketStore,
    Ticket,
    TicketFilter,
    TicketStoreError,
    ticket_filter,
)
from omnigent.factory.tickets import FILTER_COUNT_MAX, SUMMARY_STAGE_COUNT_MAX
from omnigent.factory.work_rules import software_template
from omnigent.stores.project_store.sqlalchemy_store import encode_config
from tests._helpers.statements import recorded_statements

ACTOR = EventActor(user_id="filer@example.com")
STAGES = ("open", "review", "done", "empty")
PEOPLE = ("pat@example.com", "Sam@Example.com")
#: Requesters of seeded tickets, three in a row each, in creation order.
OWNERS = (*PEOPLE, None)
INDEX = "ix_project_tickets_owner"
PRIMARY_KEYS = {
    "mysql": "PRIMARY",
    "postgresql": "project_tickets_pkey",
    "sqlite": "sqlite_autoindex_project_tickets_1",
}


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyProjectTicketStore:
    return SqlAlchemyProjectTicketStore(db_uri)


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


def _ensure_project(
    store: SqlAlchemyProjectTicketStore, project: str, *, with_kinds: bool = False
) -> None:
    workspace_id = current_workspace_id()
    with store._engine.begin() as connection:
        if (
            connection.scalar(
                sa.select(SqlProject.id).where(
                    SqlProject.workspace_id == workspace_id,
                    SqlProject.id == project,
                )
            )
            is None
        ):
            connection.execute(
                sa.insert(SqlProject).values(
                    workspace_id=workspace_id,
                    id=project,
                    name=f"Filter reads {project[:8]}",
                    user_id=None,
                    created_at=0,
                    updated_at=None,
                    config=encode_config(
                        {"factory": {"work_rules": software_template().document()}}
                    )
                    if with_kinds
                    else None,
                )
            )


def _seed(
    store: SqlAlchemyProjectTicketStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    count: int = 24,
    group: str = "owner",
) -> list[tuple[Ticket, str | None]]:
    """Tickets in three stages, each block of three holding one owner in every stage, six
    to a timestamp so ties break on id; each with the owner it should project."""
    _ensure_project(store, project, with_kinds=group == "kind")
    now = [0]
    seeded = []
    with monkeypatch.context() as patch:
        patch.setattr(ticket_store, "now_epoch", lambda: now[0])
        for index in range(count):
            now[0] = 1_000 + index // 6
            requester = OWNERS[index // 3 % 3]
            ticket = store.create_ticket(
                project,
                title=f"t{index}",
                description="",
                stage_id=STAGES[index % 3],
                actor=ACTOR,
                requested_by=requester,
                labels=(
                    [{"key": "kind", "value": ("bug", "feature")[index // 3 % 3]}]
                    if group == "kind" and index // 3 % 3 < 2
                    else []
                ),
            )
            seeded.append((ticket, requester))
    return seeded


def _walk(fetch: Callable[[str | None], Page[Ticket]]) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor = None
    while True:
        page = fetch(cursor)
        pages.append([ticket.id for ticket in page.items])
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor


def _newest(tickets: list[Ticket]) -> list[str]:
    return [
        ticket.id
        for ticket in sorted(
            tickets, key=lambda ticket: (ticket.created_at, ticket.id), reverse=True
        )
    ]


def _reads(statements: list[str]) -> list[str]:
    """The ticket reads among *statements*, without connection setup."""
    return [statement for statement in statements if "project_tickets" in statement]


def _by_id(statement: str) -> bool:
    """Whether *statement* reads tickets by primary key."""
    return "project_tickets.id IN (" in statement


@pytest.mark.parametrize("value", [PEOPLE[0], PEOPLE[1], "", PEOPLE, (PEOPLE[0], "")])
def test_filtered_pages_hold_every_match_once(
    store: SqlAlchemyProjectTicketStore,
    monkeypatch: pytest.MonkeyPatch,
    value: str | tuple[str, ...],
) -> None:
    project = uuid.uuid4().hex
    seeded = _seed(store, project, monkeypatch)
    wanted = ticket_filter(owner=value)
    assert wanted is not None
    # Across the project's stages (merged), in one stage, and in a stage with none.
    for stage in (None, "review", "empty"):
        expected = _newest(
            [
                ticket
                for ticket, owner in seeded
                if owner in (wanted.values or (wanted.value,)) and stage in (None, ticket.stage_id)
            ]
        )

        def fetch(after: str | None, stage: str | None = stage) -> Page[Ticket]:
            return store.list_tickets(
                project, stage_id=stage, stage_ids=STAGES, after=after, limit=2, owner=value
            )

        pages = _walk(fetch)
        # Every page but the last is full; together they hold each match once, in order.
        assert all(len(page) == 2 for page in pages[:-1]), stage
        assert [ticket for page in pages for ticket in page] == expected, stage
        assert stage == "empty" or expected


def test_an_owner_filter_takes_a_value_some_ticket_can_hold(
    store: SqlAlchemyProjectTicketStore, db_uri: str
) -> None:
    # Omitted is no filter, empty is "without one", and anything else is a value, exactly.
    assert ticket_filter() is None
    assert ticket_filter(owner="") == TicketFilter("owner", None)
    assert ticket_filter(owner="Pat@Example.com") == TicketFilter("owner", "Pat@Example.com")
    assert ticket_filter(owner="none") == TicketFilter("owner", "none")
    project = uuid.uuid4().hex
    refused: list[dict[str, Any]] = [
        {"owner": "x" * 257},
        # PostgreSQL text can't hold NUL, and no stored owner does.
        {"owner": "a\x00b"},
        # A filter across stages needs the project's stages, at most 20 of them.
        {"owner": PEOPLE[0], "stage_ids": ()},
        {"owner": PEOPLE[0], "stage_ids": [f"s{index}" for index in range(21)]},
    ]
    with recorded_statements(db_uri) as statements:
        for arguments in refused:
            with pytest.raises(TicketStoreError):
                store.list_tickets(project, **arguments)
        # Only the supported indexed columns are filters.
        for field in ("stage", "assignee"):
            with pytest.raises(TicketStoreError, match="unknown filter"):
                store.filter_lanes(project, field)
            with pytest.raises(TicketStoreError, match="unknown filter"):
                store.filter_counts(project, field, [PEOPLE[0]], STAGES, cap=1)
        with pytest.raises(TicketStoreError):
            store.filter_counts(project, "owner", [PEOPLE[0]] * 2 + ["a\x00b"], STAGES, cap=1)
        for values, stages in (
            ([PEOPLE[0]] * 9 + [f"user{n}@example.com" for n in range(9)], STAGES),
            ([PEOPLE[0]], [f"s{n}" for n in range(21)]),
        ):
            with pytest.raises(TicketStoreError, match="count at most"):
                store.filter_counts(project, "owner", values, stages, cap=1)
    assert statements == []


def test_lanes_seek_each_value_and_probe_once_for_none(
    store: SqlAlchemyProjectTicketStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid.uuid4().hex
    _seed(store, project, monkeypatch)
    with recorded_statements(db_uri) as statements:
        lanes = store.filter_lanes(project, "owner")
    # Index order follows each database's collation, so compare the values as a set.
    assert sorted(lanes.values) == sorted(PEOPLE)
    assert (lanes.has_none, lanes.has_more) == (True, False)
    # A seek for each value and one that finds none, then the NULL probe.
    assert len(_reads(statements)) == len(PEOPLE) + 2
    assert all("LIMIT" in statement.upper() for statement in _reads(statements))
    # Each seek orders by the owner index's whole key, after its project prefix.
    for seek in _reads(statements)[:-1]:
        order = seek.upper().rpartition("ORDER BY")[2].partition("LIMIT")[0]
        columns = [
            part.strip().split()[0].strip('`"').rpartition(".")[2] for part in order.split(",")
        ]
        assert columns == ["OWNER_ID", "STAGE_ID", "CREATED_AT", "ID"]

    monkeypatch.setattr(ticket_store, "FILTER_LANES_MAX", 1)
    with recorded_statements(db_uri) as statements:
        capped = store.filter_lanes(project, "owner")
    # A page that isn't the last seeks one past its cap and skips the NULL probe.
    assert (capped.values, capped.has_none, capped.has_more) == (lanes.values[:1], False, True)
    assert len(_reads(statements)) == 2
    monkeypatch.setattr(ticket_store, "FILTER_LANES_MAX", 2)
    exact = store.filter_lanes(project, "owner")
    assert (exact.values, exact.has_none, exact.has_more) == (lanes.values, True, False)

    # Pages resume past their last value until every value, then the NULL lane, is listed.
    monkeypatch.setattr(ticket_store, "FILTER_LANES_MAX", 1)
    pages, after = [], None
    while True:
        page = store.filter_lanes(project, "owner", after=after)
        pages.append(page)
        if not page.has_more:
            break
        after = page.values[-1]
    assert [value for page in pages for value in page.values] == lanes.values
    assert [page.has_none for page in pages] == [False] * (len(pages) - 1) + [True]
    for malformed in ("", "a\x00b"):
        with pytest.raises(TicketStoreError):
            store.filter_lanes(project, "owner", after=malformed)


@pytest.mark.parametrize(
    "change",
    [{"owner_id": "someone-else@example.com"}, {"stage_id": "empty"}],
    ids=["owner", "unlisted-stage"],
)
def test_rows_that_leave_the_filter_before_they_are_read_are_not_returned(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    project = uuid.uuid4().hex
    _seed(store, project, monkeypatch)
    session_maker = store._session

    @contextlib.contextmanager
    def change_before_rows(query_name: str) -> Iterator[Any]:
        # Change rows in the reader's own transaction, so every isolation level sees it,
        # after the keys are read and before the rows are.
        with session_maker(query_name) as session:
            execute = session.execute
            reads = 0

            def change_then_read(statement: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal reads
                if isinstance(statement, (sa.Select, sa.CompoundSelect)):
                    reads += 1
                    if reads == 2:
                        execute(
                            sa.update(SqlProjectTicket)
                            .where(SqlProjectTicket.project_id == project)
                            .values(**change)
                        )
                return execute(statement, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(session, "execute", change_then_read)
                yield session

    with monkeypatch.context() as patch:
        patch.setattr(store, "_session", change_before_rows)
        page = store.list_tickets(project, owner=PEOPLE[0], stage_ids=STAGES[:-1], limit=2)
    # The keys read were in the listing, so the cursor moves on; no row outside it returns.
    assert page.items == [] and page.next_cursor is not None


#: Each moves every ticket on to another stage that holds tickets, with the stage order a
#: listing names, so stage-by-stage reads would see one stage's tickets three times.
ROTATIONS = {
    "forward": ({"open": "review", "review": "done", "done": "open"}, STAGES),
    "backward": ({"open": "done", "done": "review", "review": "open"}, STAGES[::-1]),
}


@pytest.mark.parametrize("direction", sorted(ROTATIONS))
def test_tickets_moving_between_listed_stages_during_a_read_are_listed_once(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    project = uuid.uuid4().hex
    seeded = _seed(store, project, monkeypatch)
    expected = _newest([ticket for ticket, owner in seeded if owner == PEOPLE[0]])
    rotation, stages = ROTATIONS[direction]
    session_maker = store._session

    def rotate(execute: Any) -> None:
        for step in ("moving-", ""):
            for old, new in rotation.items():
                execute(
                    sa.update(SqlProjectTicket)
                    .where(
                        SqlProjectTicket.project_id == project,
                        SqlProjectTicket.stage_id == (f"moving-{new}" if step == "" else old),
                    )
                    .values(stage_id=f"{step}{new}")
                )

    @contextlib.contextmanager
    def move_before_key_reads(query_name: str) -> Iterator[Any]:
        # Before each read every ticket moves stage, in the reader's own transaction, so keys
        # read stage by stage in separate statements would hold a ticket twice or never.
        with session_maker(query_name) as session:
            execute = session.execute

            def move_then_read(statement: Any, *args: Any, **kwargs: Any) -> Any:
                if isinstance(statement, (sa.Select, sa.CompoundSelect)):
                    rotate(execute)
                return execute(statement, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(session, "execute", move_then_read)
                yield session

    with monkeypatch.context() as patch:
        patch.setattr(store, "_session", move_before_key_reads)
        first = store.list_tickets(project, owner=PEOPLE[0], stage_ids=stages, limit=4)
    rest = _walk(
        lambda after: store.list_tickets(
            project, owner=PEOPLE[0], stage_ids=stages, after=after or first.next_cursor, limit=4
        )
    )
    listed = [ticket.id for ticket in first.items] + [ticket for page in rest for ticket in page]
    # Every match once, in order, although each moved stage during the first page.
    assert len(set(listed)) == len(listed) and listed == expected


def test_owners_are_exact_canonical_ids(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not store.owner_comparisons_exact():
        # MySQL's default collation folds case and accents: Owner isn't offered there until
        # the owner column compares exactly, so on such a column this checks the gate only.
        assert store._dialect == "mysql" and store.filter_groups() == ("kind",)
        return
    project = uuid.uuid4().hex
    _ensure_project(store, project)
    owners = ["BuildBot", "buildbot", "pat@example.com", "pát@example.com", "none", "NONE"]
    for owner in [*owners, None]:
        store.create_ticket(
            project,
            title=owner or "nobody",
            description="",
            stage_id="open",
            actor=ACTOR,
            requested_by=owner,
        )
    lanes = store.filter_lanes(project, "owner")
    assert sorted(lanes.values) == sorted(owners) and lanes.has_none
    # Each canonical id is its own lane, matched exactly; only the empty value is "no owner".
    for owner in [*owners, ""]:
        page = store.list_tickets(project, owner=owner, stage_id="open")
        assert [ticket.title for ticket in page.items] == [owner or "nobody"], owner
    counts = store.filter_counts(project, "owner", ["BuildBot", "buildbot", ""], ["open"], cap=5)
    assert counts == {("BuildBot", "open"): 1, ("buildbot", "open"): 1, ("", "open"): 1}


def test_owner_exactness_follows_the_column_collation(
    store: SqlAlchemyProjectTicketStore, db_uri: str
) -> None:
    with recorded_statements(db_uri) as statements:
        verdicts = [store.owner_comparisons_exact() for _ in range(2)]
    lookups = [statement for statement in statements if "information_schema" in statement]
    if store._dialect != "mysql":
        assert (verdicts, lookups) == ([True, True], [])
        assert store.filter_groups() == ("owner", "kind")
        return
    with store._engine.connect() as connection:
        collation = connection.exec_driver_sql(
            "SELECT COLLATION_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = "
            "DATABASE() AND TABLE_NAME = 'project_tickets' AND COLUMN_NAME = 'owner_id'"
        ).scalar_one()
    # One lookup serves later checks; only an exact column collation offers Owner.
    assert verdicts == [collation == "utf8mb4_0900_bin"] * 2 and len(lookups) == 1


@pytest.mark.parametrize(
    "collation,exact",
    [
        ("utf8mb4_0900_bin", True),
        ("utf8mb4_bin", False),
        ("utf8mb4_0900_ai_ci", False),
        (None, False),
    ],
)
def test_mysql_owner_exactness_takes_the_exact_collation_and_caches_it(
    store: SqlAlchemyProjectTicketStore,
    monkeypatch: pytest.MonkeyPatch,
    collation: str | None,
    exact: bool,
) -> None:
    # Answer the lookup the way MySQL would, whatever this test runs on.
    lookups: list[str] = []
    clock = [100.0]

    class Lookup:
        def scalar(self, statement: Any) -> str | None:
            lookups.append(str(statement))
            return collation

    @contextlib.contextmanager
    def session(query_name: str) -> Iterator[Lookup]:
        yield Lookup()

    monkeypatch.setattr(type(store), "_dialect", property(lambda self: "mysql"))
    monkeypatch.setattr(store, "_session", session)
    monkeypatch.setattr(ticket_store.time, "monotonic", lambda: clock[0])
    assert [store.owner_comparisons_exact() for _ in range(2)] == [exact, exact]
    assert len(lookups) == 1 and "owner_id" in lookups[0]
    assert store.filter_groups() == (("owner", "kind") if exact else ("kind",))
    clock[0] += ticket_store.OWNER_COLLATION_TTL_SECONDS
    store.owner_comparisons_exact()
    assert len(lookups) == 2


def test_a_failed_owner_collation_lookup_counts_as_inexact(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.contextmanager
    def failing(query_name: str) -> Iterator[Any]:
        raise sa.exc.OperationalError("SELECT", {}, Exception("gone"))
        yield

    monkeypatch.setattr(type(store), "_dialect", property(lambda self: "mysql"))
    monkeypatch.setattr(store, "_session", failing)
    assert store.owner_comparisons_exact() is False
    assert store.filter_groups() == ("kind",)


def test_cell_counts_stop_one_past_the_cap(
    store: SqlAlchemyProjectTicketStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid.uuid4().hex
    seeded = _seed(store, project, monkeypatch)
    values = [PEOPLE[1], "", PEOPLE[1]]
    with recorded_statements(db_uri) as statements:
        counts = store.filter_counts(project, "owner", values, STAGES, cap=2)
    assert len(_reads(statements)) == 2 * len(STAGES)
    assert all("LIMIT" in statement.upper() for statement in _reads(statements))
    for value, owner in ((PEOPLE[1], PEOPLE[1]), ("", None)):
        for stage in STAGES:
            held = sum(
                1 for ticket, held_by in seeded if held_by == owner and ticket.stage_id == stage
            )
            assert counts[value, stage] == min(held, 3), (value, stage)
    assert counts[PEOPLE[1], "open"] == 3 and counts[PEOPLE[1], "empty"] == 0


def test_filtered_reads_stay_in_their_workspace_and_project(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, neighbour = uuid.uuid4().hex, uuid.uuid4().hex
    _seed(store, neighbour, monkeypatch, count=6)
    with workspace_scope(7):
        _seed(store, project, monkeypatch, count=6)
    [mine] = [ticket for ticket, _ in _seed(store, project, monkeypatch, count=1)]
    listed = store.list_tickets(project, owner=PEOPLE[0], stage_ids=STAGES).items
    assert [ticket.id for ticket in listed] == [mine.id]
    assert store.list_tickets(project, owner="", stage_ids=STAGES).items == []
    lanes = store.filter_lanes(project, "owner")
    assert (lanes.values, lanes.has_none) == ([PEOPLE[0]], False)
    counts = store.filter_counts(project, "owner", [PEOPLE[0], ""], STAGES, cap=10)
    assert counts[PEOPLE[0], "open"] == 1 and sum(counts.values()) == 1


def _filtered_reads(
    store: SqlAlchemyProjectTicketStore, project: str, group: str = "owner"
) -> None:
    """Each indexed read: cells, a resumed cell, merged stages, lanes and counts."""
    value = PEOPLE[0] if group == "owner" else "bug"
    for lane in (value, ""):
        first = store.list_tickets(project, stage_id="open", limit=1, **{group: lane})
        if first.next_cursor is not None:
            store.list_tickets(
                project, stage_id="open", after=first.next_cursor, limit=1, **{group: lane}
            )
    store.list_tickets(project, stage_ids=STAGES[:2], limit=1, **{group: value})
    lanes = store.filter_lanes(project, group)
    if group == "kind":
        assert set(lanes.values) == {"bug", "feature"} and lanes.has_none
    store.filter_counts(project, group, [value, ""], ["open"], cap=5)


def test_filtered_reads_name_their_index_only_on_mysql(
    store: SqlAlchemyProjectTicketStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid.uuid4().hex
    _seed(store, project, monkeypatch, count=12)
    with recorded_statements(db_uri) as statements:
        _filtered_reads(store, project)
    reads = _reads(statements)
    by_id = [statement for statement in reads if _by_id(statement)]
    ranges = [statement for statement in reads if not _by_id(statement)]
    # Index ranges carry a LIMIT; the merged list reads both stages' keys in one statement,
    # then its rows by primary key. Three cells, the key read, four lane seeks and probes,
    # and two counts make ten.
    assert len(ranges) == 10 and all("LIMIT" in statement.upper() for statement in ranges)
    assert len(by_id) == 1
    [union] = [statement for statement in ranges if "UNION ALL" in statement]
    hint = f"FORCE INDEX ({INDEX})"
    if store._dialect == "mysql":
        assert all(hint in statement for statement in ranges)
        # Every stage's subquery names the index, not just the first.
        assert union.count(hint) == union.upper().count("LIMIT") == 2
        assert "FORCE INDEX (PRIMARY)" in by_id[0]
    else:
        assert not any("FORCE INDEX" in statement for statement in reads)


def test_a_list_across_stages_reads_only_the_rows_it_returns(
    store: SqlAlchemyProjectTicketStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid.uuid4().hex
    _seed(store, project, monkeypatch)
    with recorded_statements(db_uri) as statements:
        page = store.list_tickets(project, owner=PEOPLE[0], stage_ids=STAGES, limit=2)
    keys, rows = _reads(statements)
    # One statement reads every stage's keys, from one snapshot; the page's rows, with their
    # sealed fields, come once.
    assert "UNION ALL" in keys and keys.upper().count("LIMIT") == len(STAGES)
    assert "project_tickets.tags" not in keys
    assert _by_id(rows) and "project_tickets.tags" in rows
    # The id list binds one parameter per returned row, however each driver spells them.
    ids = rows.split("project_tickets.id IN (", 1)[1].split(" AND ", 1)[0]
    assert ids.count(",") + 1 == 2
    assert len(page.items) == 2 and page.next_cursor is not None


def _plan_problems(dialect: str, plan: Any, index: str) -> list[str]:
    """Why a captured plan isn't one range of *index* without a sort, if it isn't."""
    if dialect == "mysql":
        rows = [row for row in plan if row["table"] == "project_tickets"]
        return [
            f"{row}"
            for row in rows
            if row["key"] != index or "filesort" in (row["Extra"] or "").lower()
        ] + ([] if rows else ["no project_tickets row"])
    if dialect == "postgresql":
        nodes, pending = [], [plan[0]["Plan"]]
        while pending:
            node = pending.pop()
            nodes.append(node)
            pending.extend(node.get("Plans", []))
        tables = [node for node in nodes if node.get("Relation Name") == "project_tickets"]
        return [
            json.dumps(node)
            for node in nodes
            if "Sort" in node["Node Type"] or (node in tables and node.get("Index Name") != index)
        ] + ([] if tables else ["no project_tickets scan"])
    details = [row[-1] for row in plan if "project_tickets" in row[-1]]
    return [
        detail
        for detail in [row[-1] for row in plan]
        if "TEMP B-TREE" in detail
        or ("project_tickets" in detail and f"INDEX {index} " not in f"{detail} ")
    ] + ([] if details else ["no project_tickets search"])


@pytest.mark.parametrize("group", ["owner", "kind"])
def test_filtered_reads_use_their_index_without_sorting(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    dialect = store._dialect
    if dialect not in ("mysql", "postgresql", "sqlite"):
        pytest.skip("Plan shapes are checked on MySQL, PostgreSQL and SQLite.")
    project = uuid.uuid4().hex
    for other in [uuid.uuid4().hex for _ in range(3)]:
        _seed(store, other, monkeypatch, count=12, group=group)
    _seed(store, project, monkeypatch, group=group)
    captured: list[tuple[str, Any]] = []

    def capture(conn: Any, cursor: Any, statement: str, parameters: Any, *args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "project_tickets" in statement:
            captured.append((statement, parameters))

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        _filtered_reads(store, project, group)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    # The reads above, the primary-key read included, as counted for the hint test.
    assert len(captured) >= 8
    problems: dict[str, list[str]] = {}
    with store._engine.begin() as connection:
        if dialect == "postgresql":
            connection.exec_driver_sql("ANALYZE project_tickets")
            # A table this small favours scanning and sorting; with those priced out, a
            # read its index can't serve in order shows another index or a sort.
            for method in ("seqscan", "bitmapscan", "sort"):
                connection.exec_driver_sql(f"SET LOCAL enable_{method} = off")
        for statement, parameters in captured:
            if dialect == "mysql":
                # Statistics stay stale: the hint must hold without them.
                result = connection.exec_driver_sql("EXPLAIN " + statement, parameters)
                plan: Any = [dict(row) for row in result.mappings()]
            elif dialect == "postgresql":
                raw = connection.exec_driver_sql(
                    "EXPLAIN (FORMAT JSON) " + statement, parameters
                ).scalar_one()
                plan = raw if isinstance(raw, list) else json.loads(raw)
            else:
                plan = connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                ).all()
            index = PRIMARY_KEYS[dialect] if _by_id(statement) else f"ix_project_tickets_{group}"
            found = _plan_problems(dialect, plan, index)
            if found:
                problems[statement] = found
    print(f"{dialect} filtered-read plans checked: {len(captured)}")
    assert problems == {}


def test_priority_pages_use_bounded_index_ranges(
    store: SqlAlchemyProjectTicketStore,
) -> None:
    """Guard priority keysets, tenant isolation and a single bounded SQL statement per page."""
    from sqlalchemy.dialects import mysql, postgresql, sqlite

    project, other = uuid.uuid4().hex, uuid.uuid4().hex
    for selected in (project, other):
        _ensure_project(store, selected)
    seeded = []
    for index, level in enumerate((0, 4, 2, 1, 3, 1, 0, 2, 1, 3, 4, 0)):
        ticket = store.create_ticket(
            project, title="Queue", description="", stage_id="open", priority=level, actor=ACTOR
        )
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.workspace_id == 0,
                    SqlProjectTicket.project_id == project,
                    SqlProjectTicket.id == ticket.id,
                )
                .values(created_at=1000 + index // 5)
            )
        seeded.append(store.get_ticket(project, ticket.id))
    for selected, stage in ((other, "open"), (project, "done")):
        store.create_ticket(
            selected, title="Outside", description="", stage_id=stage, priority=1, actor=ACTOR
        )
    with workspace_scope(7):
        _ensure_project(store, project)
        store.create_ticket(
            project,
            title="Other workspace",
            description="",
            stage_id="open",
            priority=1,
            actor=ACTOR,
        )
    expected = sorted(seeded, key=lambda ticket: (ticket.created_at, ticket.id), reverse=True)
    expected.sort(key=lambda ticket: ticket.priority or 5)
    captured = []

    def capture(
        _conn: Any, _cursor: Any, statement: str, parameters: Any, context: Any, _many: Any
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "project_tickets" in statement:
            captured.append((statement, parameters, context.invoked_statement))

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        pages = _walk(
            lambda after: store.list_tickets(
                project, stage_id="open", order="priority", after=after, limit=2
            )
        )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    assert [ticket for page in pages for ticket in page] == [ticket.id for ticket in expected]
    assert all(len(page) == 2 for page in pages)
    assert len(captured) == len(pages)
    assert all("LIMIT" in statement for statement, _, _ in captured)
    statement, parameters, expression = captured[0]
    # Each level has its own backwards index scan; the outer sort sees at most 5 * 3 keys.
    assert statement.upper().count("LIMIT") == 6
    for dialect in (sqlite.dialect(), postgresql.dialect(), mysql.dialect()):
        compiled = str(expression.compile(dialect=dialect))
        assert compiled.upper().count("LIMIT") == 6
        if dialect.name == "mysql":
            assert compiled.count("FORCE INDEX (ix_project_tickets_stage_priority)") == 5
        else:
            assert "FORCE INDEX" not in compiled
        print(f"{dialect.name} priority SQL: {compiled}")
    if store._dialect == "sqlite":
        with store._engine.connect() as connection:
            plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
        details = [row[-1] for row in plan]
        assert sum("ix_project_tickets_stage_priority" in detail for detail in details) == 5, (
            details
        )
        assert all(
            "USE TEMP B-TREE" not in detail for detail in details if "project_tickets" in detail
        )
    first = store.list_tickets(project, stage_id="open", order="priority", limit=2)
    newest = store.list_tickets(project, stage_id="open", limit=2)
    for order, after in (("newest", first.next_cursor), ("priority", newest.next_cursor)):
        with pytest.raises(TicketStoreError, match="cursor"):
            store.list_tickets(project, stage_id="open", order=order, after=after)
    for filters in ({}, {"stage_id": "open", "owner": ""}, {"stage_id": "open", "kind": ""}):
        with pytest.raises(TicketStoreError, match="requires stage_id"):
            store.list_tickets(project, order="priority", **filters)


@pytest.mark.parametrize("levels", [(1,), (1, 2), (0, 2, 2)])
@pytest.mark.parametrize("order", ["newest", "priority"])
def test_priority_filter_ranges_counts_and_cursors(
    store: SqlAlchemyProjectTicketStore, db_uri: str, levels: tuple[int, ...], order: str
) -> None:
    """Guard bounded level seeks, atomic stage counts and gap-free merges in both orders."""
    from sqlalchemy.dialects import mysql, postgresql, sqlite

    project = uuid.uuid4().hex
    _ensure_project(store, project)
    seeded = []
    for index, level in enumerate((0, 1, 2, 3, 4, 2, 0, 1, 1, 2, 0)):
        row = store.create_ticket(
            project,
            title="Selected work",
            description="",
            stage_id="open",
            priority=level,
            actor=ACTOR,
        )
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.project_id == project,
                    SqlProjectTicket.id == row.id,
                    SqlProjectTicket.workspace_id == 0,
                )
                .values(created_at=1000 + index // 3)
            )
        seeded.append(store.get_ticket(project, row.id))
    store.create_ticket(
        project,
        title="Other stage",
        description="",
        stage_id="done",
        priority=levels[0],
        actor=ACTOR,
    )
    expected = sorted(
        [row for row in seeded if row.priority in levels],
        key=lambda row: (row.created_at, row.id),
        reverse=True,
    )
    if order == "priority":
        expected.sort(key=lambda row: row.priority or 5)
    expressions = []
    captured = []

    def capture(
        _conn: Any, _cursor: Any, sql: str, parameters: Any, context: Any, _many: Any
    ) -> None:
        if isinstance(context.invoked_statement, sa.sql.Select):
            expressions.append(context.invoked_statement)
            captured.append((sql, parameters))

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        after, found = None, []
        while True:
            page = store.list_tickets(
                project, stage_id="open", priority=levels, order=order, after=after, limit=2
            )
            found.extend(row.id for row in page.items)
            if page.next_cursor is None:
                break
            last = page.items[-1]
            raw = f"{last.created_at}:{last.id}"
            assert page.next_cursor == (f"p:{last.priority}:{raw}" if order == "priority" else raw)
            after = page.next_cursor
        assert found == [row.id for row in expected]
        compiled = str(
            expressions[0].compile(
                dialect=mysql.dialect(),
            )
        )
        n = len(set(levels))
        assert compiled.count("FORCE INDEX (ix_project_tickets_stage_priority)") == n
        assert compiled.count("project_tickets.priority =") == n + (order == "priority")
        assert compiled.count("project_tickets.stage_id =") == n
        assert compiled.upper().count("LIMIT") == n + 1
        assert "FORCE INDEX (PRIMARY)" in compiled
        if len(expressions) > 1:
            following = str(expressions[1].compile(dialect=mysql.dialect()))
            ranges = following.split("FORCE INDEX (ix_project_tickets_stage_priority)")[1:]
            assert all(" < " in part for part in (ranges if order == "newest" else ranges[:1]))
        expressions.clear()
        captured.clear()
        with recorded_statements(db_uri) as statements:
            counts = store.stage_counts(project, ["open", "done", "empty"], cap=2, priority=levels)
        assert counts == {"open": min(3, len(expected)), "done": 1, "empty": 0}
        assert len(_reads(statements)) == len(expressions) == 3
        for expression, (statement, parameters) in zip(expressions, captured, strict=True):
            assert ("FORCE INDEX (ix_project_tickets_stage_priority)" in statement) == (
                store._dialect == "mysql"
            )
            for dialect in (sqlite.dialect(), postgresql.dialect(), mysql.dialect()):
                compiled = expression.compile(dialect=dialect)
                sql = str(compiled)
                assert ("FORCE INDEX (ix_project_tickets_stage_priority)" in sql) == (
                    dialect.name == "mysql"
                )
                assert "project_tickets.priority IN" in sql and "project_tickets.stage_id =" in sql
                assert sql.upper().count("LIMIT") == 1 and "count(" in sql
                assert "ORDER BY" not in sql.upper()
                assert compiled.params["param_1"] == 3
            if store._dialect == "sqlite":
                with store._engine.connect() as connection:
                    plan = connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + statement, parameters
                    ).all()
                assert _plan_problems("sqlite", plan, "ix_project_tickets_stage_priority") == []
        assert store.stage_counts(project, ["open"], cap=100, priority=levels) == {
            "open": len(expected)
        }
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    if order == "priority":
        with pytest.raises(TicketStoreError, match="cursor"):
            store.list_tickets(
                project,
                stage_id="open",
                priority=levels,
                order=order,
                after=f"p:4:1000:{expected[0].id}",
            )


@pytest.mark.parametrize("source,target", [(1, 2), (2, 1)])
@pytest.mark.parametrize("size", [1, FILTER_COUNT_MAX])
def test_priority_count_survives_movement_between_selected_levels(
    store: SqlAlchemyProjectTicketStore, source: int, target: int, size: int
) -> None:
    """Guard counts and overflow against a committed priority move after the first read."""
    project = uuid.uuid4().hex
    _ensure_project(store, project)
    tickets = [
        store.create_ticket(
            project,
            title="Counted work",
            description="",
            stage_id="open",
            priority=source,
            actor=ACTOR,
        )
        for _ in range(size)
    ]
    moved = False

    def read_committed(connection: sa.Connection) -> None:
        # MySQL's default repeatable read would hide the inter-statement race.
        if store._dialect != "sqlite":
            connection.execution_options(isolation_level="READ COMMITTED")

    def move(
        reader: Any, _cursor: Any, sql: str, _parameters: Any, _context: Any, _many: Any
    ) -> None:
        nonlocal moved
        if moved or "count(" not in sql.lower() or "project_tickets" not in sql:
            return
        moved = True
        with store._engine.begin() as writer:
            assert writer.connection is not reader.connection
            result = writer.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.workspace_id == 0,
                    SqlProjectTicket.project_id == project,
                    SqlProjectTicket.id == tickets[0].id,
                )
                .values(priority=target)
            )
            assert result.rowcount == 1

    sa.event.listen(store._engine, "engine_connect", read_committed)
    sa.event.listen(store._engine, "after_cursor_execute", move)
    try:
        count = store.stage_counts(project, ["open"], cap=FILTER_COUNT_MAX, priority=(1, 2))[
            "open"
        ]
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", move)
        sa.event.remove(store._engine, "engine_connect", read_committed)
    assert moved
    assert {"count": min(count, FILTER_COUNT_MAX), "more": count > FILTER_COUNT_MAX} == {
        "count": size,
        "more": False,
    }


@pytest.mark.parametrize(
    "cap,expected_transactions", [(SUMMARY_STAGE_COUNT_MAX, 2), (FILTER_COUNT_MAX, 1)]
)
def test_priority_counts_bound_rows_per_transaction(
    store: SqlAlchemyProjectTicketStore, cap: int, expected_transactions: int
) -> None:
    """Guard production count batches against shared transactions and stage overreads."""
    project = uuid.uuid4().hex
    _ensure_project(store, project)
    ticket = store.create_ticket(
        project, title="Counted work", description="", stage_id="open", actor=ACTOR
    )
    table = SqlProjectTicket.__table__
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(
                sa.select(table).where(
                    table.c.workspace_id == 0,
                    table.c.project_id == project,
                    table.c.id == ticket.id,
                )
            )
            .mappings()
            .one()
        )
    stages = [f"stage-{index}" for index in range(STAGES_MAX)]
    for stage in stages:
        rows = [
            {
                **template,
                "id": uuid.uuid4().hex,
                "stage_id": stage,
                "priority": index % 5,
                "number": None,
            }
            for index in range(cap + 2)
        ]
        for offset in range(0, len(rows), 200):
            with store._engine.begin() as connection:
                connection.execute(table.insert(), rows[offset : offset + 200])
    transactions: dict[Any, list[Any]] = {}

    def capture(
        connection: Any, _cursor: Any, sql: str, _parameters: Any, context: Any, _many: Any
    ) -> None:
        if "project_tickets" in sql and sql.lstrip().upper().startswith("SELECT"):
            transactions.setdefault(connection.get_transaction(), []).append(
                context.invoked_statement.get_final_froms()[0].element
            )

    for priority in (range(5), None):
        transactions.clear()
        sa.event.listen(store._engine, "before_cursor_execute", capture)
        try:
            counts = store.stage_counts(project, stages, cap=cap, priority=priority)
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", capture)
        assert counts == dict.fromkeys(stages, cap + 1)
        # Replay after recording, so measurement adds no reads to the counted transactions.
        with store._engine.connect() as connection:
            work = [
                sum(len(connection.execute(source).all()) for source in sources)
                for sources in transactions.values()
            ]
        if priority is None:
            assert work == [STAGES_MAX * (cap + 1)], work
        else:
            assert max(work) <= 10_001, work
            assert sum(work) == STAGES_MAX * (cap + 1), work
            assert len(work) == expected_transactions, work


def test_stage_counts_refuses_too_many_distinct_stages(
    store: SqlAlchemyProjectTicketStore,
) -> None:
    """Guard the stage fan-out bound before a count opens any read transactions."""
    with pytest.raises(TicketStoreError, match="stages"):
        store.stage_counts(
            uuid.uuid4().hex, [f"stage-{i}" for i in range(STAGES_MAX + 1)], cap=100
        )


@pytest.mark.parametrize(
    "filters",
    [
        {"priority": []},
        {"priority": [-1]},
        {"priority": [5]},
        {"priority": [True]},
        {"priority": [1.5]},
        {"priority": ["1"]},
        {"priority": [1], "owner": ""},
        {"priority": [1], "kind": ""},
    ],
)
def test_priority_filter_refuses_invalid_intersections(
    store: SqlAlchemyProjectTicketStore, filters: dict[str, Any]
) -> None:
    """Guard malformed selections and intersections before any listing can widen silently."""
    with pytest.raises(TicketStoreError):
        store.list_tickets(uuid.uuid4().hex, stage_id="open", **filters)
    with pytest.raises(TicketStoreError, match="stage_id"):
        store.list_tickets(uuid.uuid4().hex, priority=[1])
