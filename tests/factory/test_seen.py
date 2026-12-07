"""Board read markers preserve their stored schema and indexed preference access."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlPreference, current_workspace_id, workspace_scope
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.factory.seen import (
    IMPORT_OVERFLOW_PREFIX,
    IMPORT_PRUNE_PAGE_MAX,
    IMPORTED_MARKERS_MAX,
    SEEN_MARKERS_MAX,
    SeenState,
    SqlAlchemyFactorySeenStore,
    seen_key,
)

NOW = 1_800_000_000
PERSON = "pat@example.com"


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyFactorySeenStore:
    return SqlAlchemyFactorySeenStore(db_uri)


def _ticket(index: int) -> str:
    return f"{index:032x}"


def test_the_value_is_the_documented_version_1() -> None:
    """Seen-state persistence round-trips version one and treats unreadable rows as empty."""
    state = SeenState()
    state.mark(_ticket(1), 4, NOW)
    assert json.loads(state.serialized()) == {
        "v": 1,
        "seen": {_ticket(1): [4, NOW]},
        "floor": 0,
    }
    assert SeenState.parse(state.serialized()) == state
    for raw in ("not json", '{"v": 2, "seen": {}}', "[]", None):
        assert SeenState.parse(raw) == SeenState()
    junk = {"v": 1, "seen": {"a": [1], "b": [1, 2]}, "floor": "x"}
    assert SeenState.parse(json.dumps(junk)) == SeenState(seen={"b": (1, 2)})


def test_legacy_inbox_fields_are_ignored() -> None:
    """Legacy inbox fields cannot reappear when current seen state is serialized."""
    raw = json.dumps(
        {
            "v": 1,
            "seen": {_ticket(1): [4, NOW]},
            "floor": NOW - 1,
            "cc": [{"ticket_id": _ticket(2), "position": 1, "raised_at": NOW}],
            "asks": [{"ticket_id": _ticket(3), "position": 2, "raised_at": NOW}],
            "asks_more": True,
        }
    )
    state = SeenState.parse(raw)
    assert state == SeenState(seen={_ticket(1): (4, NOW)}, floor=NOW - 1)
    assert set(json.loads(state.serialized())) == {"v", "seen", "floor"}


def test_markers_keep_their_bounds() -> None:
    state = SeenState()
    for index in range(SEEN_MARKERS_MAX + 10):
        state.mark(_ticket(index), 1, NOW + index)
    state.fit(NOW + 100)
    assert len(state.seen) == SEEN_MARKERS_MAX and _ticket(0) not in state.seen
    assert state.floor == NOW + 9
    assert state.is_read(_ticket(0), 99, NOW + 9)
    assert not state.is_read(_ticket(0), 1, NOW + 10)
    # The marker just written stays when the others are as new, or newer after the
    # clock went back; the oldest of the others goes instead.
    new = _ticket(SEEN_MARKERS_MAX)
    for others_at in (NOW, NOW + 1000):
        state = SeenState(seen={_ticket(i): (1, others_at) for i in range(SEEN_MARKERS_MAX)})
        state.mark(new, 3, NOW)
        state.fit(NOW, keep=new)
        assert len(state.seen) == SEEN_MARKERS_MAX and state.seen[new] == (3, NOW)
        assert state.floor == others_at


def test_rows_are_read_by_key_prefix_and_written_under_their_lock(
    db_uri: str, store: SqlAlchemyFactorySeenStore
) -> None:
    """Indexed seen-row reads exclude other people and namespaces; concurrent marks survive."""
    projects = sorted(uuid.uuid4().hex for _ in range(3))
    for project in projects:
        store.update(PERSON, project, lambda state, now: state.mark(_ticket(1), 2, now))
    store.update("other@example.com", projects[0], lambda state, now: state.mark("x", 1, now))
    # Other preferences, theirs and other people's, aren't Factory rows.
    write = make_named_managed_session_maker(get_or_create_engine(db_uri), query_name_prefix="t")
    with write("seed_preferences") as session:
        for key in ("project_order", "shared.v1.meta", "factory_seem"):
            upsert_preference_row(session, user_id=PERSON, key=key, value="{}")
        session.commit()
    reads = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append((statement, parameters))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        first, cursor = store.boards(PERSON, limit=2)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert len(reads) == 1
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + reads[0][0], reads[0][1]).all()
            )
        assert "key>? AND key<?" in plan, plan
    assert [project for project, _ in first] == projects[:2] and cursor == projects[1]
    rest, end = store.boards(PERSON, after=cursor)
    assert [project for project, _ in rest] == projects[2:] and end is None
    assert first[0][1].seen == {_ticket(1): (2, first[0][1].seen[_ticket(1)][1])}
    assert store.get(PERSON, uuid.uuid4().hex) == SeenState()
    selected = dict(store.get_many(PERSON, [projects[0], projects[2], uuid.uuid4().hex]))
    assert set(selected) == {projects[0], projects[2]}
    assert selected[projects[0]].seen == first[0][1].seen
    assert store.get_many("absent@example.test", projects) == []
    collision = seen_key("0" * 32) + "-unrelated"
    with write("seed_collision") as session:
        upsert_preference_row(session, user_id=PERSON, key=collision, value="{}")
        session.commit()
    empty, continuation = store.boards(PERSON, limit=1)
    assert empty == [] and continuation == "seen:" + collision
    resumed, _ = store.boards(PERSON, after=continuation)
    assert [project for project, _ in resumed] == projects
    with pytest.raises(ValueError, match="invalid board cursor"):
        store.boards(PERSON, after="invalid")
    with pytest.raises(ValueError, match="invalid board page"):
        store.get_many(PERSON, projects * 100)

    # Concurrent writers to one row all land.
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []

    def add(index: int) -> None:
        try:
            barrier.wait(10)
            store.update(
                PERSON, projects[1], lambda state, now: state.mark(_ticket(index + 10), index, now)
            )
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    markers = store.get(PERSON, projects[1]).seen
    assert all(markers[_ticket(index + 10)][0] == index for index in range(6))

    assert store.delete_project(projects[0], [PERSON, "nobody@example.com"]) == 1
    assert "x" in store.get("other@example.com", projects[0]).seen
    assert [project for project, _ in store.boards(PERSON)[0]] == projects[1:]
    assert seen_key(projects[0]) == f"factory_seen:{projects[0]}"


def test_import_overflow_is_private_capped_and_lazily_pruned(
    db_uri: str,
    store: SqlAlchemyFactorySeenStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real preference grid guards spill retention bounds and cleanup across private scopes."""
    from omnigent.factory import seen
    from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore

    clock = [NOW]
    monkeypatch.setattr(seen, "now_epoch", lambda: clock[0])
    project = uuid.uuid4().hex
    incarnation = uuid.uuid4().hex
    markers = [
        f"{_ticket(i)}:{incarnation}" for i in range(IMPORTED_MARKERS_MAX + SEEN_MARKERS_MAX + 1)
    ]

    def fill(state, now):
        for index, marker in enumerate(markers):
            state.mark(marker, index, now + index)

    for workspace, user in ((0, PERSON), (0, "other@example.com"), (1, PERSON)):
        with workspace_scope(workspace):
            store.update(user, project, fill)
    key = IMPORT_OVERFLOW_PREFIX + project

    def stored(user=PERSON):
        with store._session("inspect_private_overflow") as session:
            row = session.get(SqlPreference, (current_workspace_id(), user, key))
            return json.loads(row.value)["seen"] if row else {}

    spill = stored()
    assert len(spill) == IMPORTED_MARKERS_MAX
    assert markers[0] not in spill and list(spill) == markers[1 : IMPORTED_MARKERS_MAX + 1]
    assert all(type(position) is int for position in spill.values())
    tickets = SqlAlchemyProjectTicketStore(db_uri)
    from omnigent.db.db_models import SqlProjectTicketEvent
    from omnigent.factory.external_refs import EXTERNAL_CREATE_KEY
    from omnigent.factory.ticket_store import EVENT_KINDS
    from tests._helpers.statements import recorded_statements

    damaged, healthy = _ticket(1), _ticket(IMPORTED_MARKERS_MAX)
    with tickets._session_immediate("seed_pruning_incarnations") as session:
        for ticket_id in (_ticket(i) for i in range(1, IMPORTED_MARKERS_MAX + 1)):
            session.add(
                SqlProjectTicketEvent(
                    project_id=project,
                    ticket_id=ticket_id,
                    id=ticket_id,
                    position=0,
                    kind=EVENT_KINDS["created"],
                    user_id=PERSON,
                    payload={EXTERNAL_CREATE_KEY: {"incarnation": incarnation}},
                    created_at=NOW,
                    notification_state=0,
                )
            )
    # Read-only pruning of live markers must not rewrite the large preference parcel.
    with store._session("inspect_unchanged_parcel") as session:
        before = session.get(SqlPreference, (0, PERSON, key)).value
    with recorded_statements(db_uri) as unchanged:
        for _ in range(2):
            store.read_imports(
                PERSON, project, [], lambda ids: tickets.ticket_incarnation_page(project, ids)
            )
            clock[0] += 60
    with store._session("inspect_unchanged_parcel") as session:
        assert session.get(SqlPreference, (0, PERSON, key)).value == before
    assert not any(
        sql.lstrip().upper().startswith("UPDATE ") and "preferences" in sql for sql in unchanged
    )
    clock[0] = NOW
    with tickets._session_immediate("leave_pruning_survivors") as session:
        session.execute(
            sa.delete(SqlProjectTicketEvent).where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.id.not_in([damaged, healthy]),
            )
        )
    with tickets._session_immediate("damage_off_page_creation") as session:
        session.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.id == damaged,
            )
            .values(
                payload=sa.type_coerce(sa.literal(b"damaged pruning metadata"), sa.LargeBinary)
            )
        )
    # A corrupt off-page entry must neither block a healthy page nor stall pruning.
    with recorded_statements(db_uri) as statements:
        page, _ = store.read_imports(
            PERSON, project, [healthy], lambda ids: tickets.ticket_incarnation_page(project, ids)
        )
    assert page.seen[markers[IMPORTED_MARKERS_MAX]][0] == IMPORTED_MARKERS_MAX
    assert markers[1] in stored()
    assert len(stored()) == IMPORTED_MARKERS_MAX - IMPORT_PRUNE_PAGE_MAX + 1
    # The hot row and single overflow row both use the complete preference primary key.
    preference_reads = [
        statement.replace('"', "").replace("`", "")
        for statement in statements
        if "SELECT" in statement.upper() and "preferences" in statement
    ]
    assert len(preference_reads) == 2
    assert all(
        all(
            column + " =" in statement
            for column in ("preferences.workspace_id", "preferences.user_id", "preferences.key")
        )
        for statement in preference_reads
    )
    for _ in range(2 * IMPORTED_MARKERS_MAX // IMPORT_PRUNE_PAGE_MAX):
        clock[0] += 60
        store.read_imports(
            PERSON, project, [], lambda ids: tickets.ticket_incarnation_page(project, ids)
        )
    assert set(stored()) == {markers[1], markers[IMPORTED_MARKERS_MAX]}
    with tickets._session_immediate("delete_pruning_incarnations") as session:
        session.execute(
            sa.delete(SqlProjectTicketEvent).where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
            )
        )
    store.read_imports(
        PERSON, project, [], lambda ids: tickets.ticket_incarnation_page(project, ids)
    )
    assert stored() == {} and not store.get(PERSON, project).overflow
    assert len(stored("other@example.com")) == IMPORTED_MARKERS_MAX
    with workspace_scope(1):
        assert len(stored()) == IMPORTED_MARKERS_MAX
