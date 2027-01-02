"""Owner-filtered Factory ticket reads on every supported database: one index range per
board cell, stage pages merged newest first, lane skip scans and capped cell counts.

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
from omnigent.factory.identity_store import identity_key
from omnigent.factory.ticket_store import (
    EventActor,
    Page,
    SqlAlchemyProjectTicketStore,
    Ticket,
    TicketFilter,
    TicketStoreError,
    ticket_filter,
)
from omnigent.factory.work_rules import software_template
from omnigent.stores.project_store.sqlalchemy_store import encode_config
from tests._helpers.statements import recorded_statements

ACTOR = EventActor(user_id="filer@example.com")
STAGES = ("open", "review", "done", "empty")
PEOPLE = ("pat@example.com", "Sam@Example.com")
#: Requesters of seeded tickets, three in a row each, in creation order.
OWNERS = (*PEOPLE, None)
INDEX = "ix_project_tickets_owner"
#: Assignee API ids: the Lead and another role, by the id the API shows.
ROLES = ("orchestrator", "0123456789abcdef0123456789abcdef")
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
                labels=_labels(group, index // 3 % 3),
            )
            seeded.append((ticket, requester))
    return seeded


def _labels(group: str, block: int) -> list[dict[str, str]]:
    """Seeded labels: two blocks carry a kind or a role, and the third none or a person."""
    if group == "kind" and block < 2:
        return [{"key": "kind", "value": ("bug", "feature")[block]}]
    if group == "assignee":
        stored = identity_key(ROLES[block]) if block < 2 else None
        return [{"key": "assignee", "value": f"identity:{stored}" if stored else PEOPLE[0]}]
    return []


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


def test_an_assignee_filter_selects_a_role_by_its_api_id(
    store: SqlAlchemyProjectTicketStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = uuid.uuid4().hex
    seeded = _seed(store, project, monkeypatch, count=9, group="assignee")
    by_block = [
        [ticket.id for ticket, _ in seeded[block * 3 : block * 3 + 3]] for block in range(3)
    ]
    # The Lead by its API id, another role by its id, and "" for a person or no assignee.
    for value, expected in ((ROLES[0], by_block[0]), (ROLES[1], by_block[1]), ("", by_block[2])):
        page = store.list_tickets(project, stage_ids=STAGES, assignee=value)
        assert sorted(ticket.id for ticket in page.items) == sorted(expected), value
    counts = store.filter_counts(project, "assignee", [ROLES[0], ""], ["open"], cap=5)
    assert counts == {(ROLES[0], "open"): 1, ("", "open"): 1}
    with recorded_statements(db_uri) as statements:
        for refused in ({"assignee": "Lead"}, {"assignee": ROLES[0], "kind": "bug"}):
            with pytest.raises(TicketStoreError):
                store.list_tickets(project, stage_id="open", **refused)
    assert statements == []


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
        for field in ("stage", "priority"):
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
        assert store._dialect == "mysql" and store.filter_groups() == ("kind", "assignee")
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
        assert store.filter_groups() == ("owner", "kind", "assignee")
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
    assert store.filter_groups() == (
        ("owner", "kind", "assignee") if exact else ("kind", "assignee")
    )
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
    assert store.filter_groups() == ("kind", "assignee")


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
    value = {"owner": PEOPLE[0], "kind": "bug", "assignee": ROLES[0]}[group]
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
    if group == "assignee":
        assert set(lanes.values) == {identity_key(role) for role in ROLES} and lanes.has_none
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


@pytest.mark.parametrize("group", ["owner", "kind", "assignee"])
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
    for filters in (
        {},
        {"stage_id": "open", "owner": ""},
        {"stage_id": "open", "kind": ""},
        {"stage_id": "open", "assignee": ""},
    ):
        with pytest.raises(TicketStoreError, match="requires stage_id"):
            store.list_tickets(project, order="priority", **filters)
