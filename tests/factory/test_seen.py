"""People's ``factory_seen:<project>`` rows: the value's format and bounds, and locked
read-modify-writes."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import workspace_scope
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.factory import seen
from omnigent.factory.seen import (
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


def test_the_value_fits_its_size_by_dropping_oldest_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SeenState()
    for index in range(10):
        state.mark(_ticket(index), 1, NOW + index)
    bound = len(state.serialized().encode()) - 100
    monkeypatch.setattr(seen, "SEEN_VALUE_MAX_BYTES", bound)
    state.fit(NOW)
    assert len(state.seen) < 10
    assert state.floor == NOW + 9 - len(state.seen)
    assert len(state.serialized().encode()) <= bound
    # The size bound spares the kept marker too, even as the oldest.
    state.mark(_ticket(0), 1, NOW)
    state.fit(NOW, keep=_ticket(0))
    assert _ticket(0) in state.seen
    assert len(state.serialized().encode()) <= bound


def test_a_marker_never_moves_back() -> None:
    state = SeenState()
    state.mark(_ticket(1), 1, NOW)
    state.mark(_ticket(1), 0, NOW + 1)
    assert state.seen[_ticket(1)] == (1, NOW + 1)
    assert state.read_past(_ticket(1), 1)
    assert not state.read_past(_ticket(1), 2)


def test_rows_are_read_by_key_prefix_and_written_under_their_lock(
    db_uri: str, store: SqlAlchemyFactorySeenStore
) -> None:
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
