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
    ASKS_MAX,
    CC_MAX,
    CC_MAX_AGE_SECONDS,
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


def _entry(index: int, raised_at: int) -> dict[str, object]:
    return {"ticket_id": _ticket(index), "position": index, "raised_at": raised_at}


def test_the_value_is_the_documented_version_1() -> None:
    state = SeenState()
    state.mark(_ticket(1), 4, NOW)
    state.add("cc", {**_entry(2, NOW), "raised_by": PERSON})
    state.add("asks", _entry(3, NOW))
    assert json.loads(state.serialized()) == {
        "v": 1,
        "seen": {_ticket(1): [4, NOW]},
        "floor": 0,
        "cc": [{**_entry(2, NOW), "raised_by": PERSON}],
        "asks": [_entry(3, NOW)],
        "asks_more": False,
    }
    assert SeenState.parse(state.serialized()) == state
    # Anything unreadable, or another version, reads as nothing seen.
    for raw in ("not json", '{"v": 2, "seen": {}}', "[]", None):
        assert SeenState.parse(raw) == SeenState()
    junk = {"v": 1, "seen": {"a": [1], "b": [1, 2]}, "cc": [{"ticket_id": 1}], "floor": "x"}
    assert SeenState.parse(json.dumps(junk)) == SeenState(seen={"b": (1, 2)})


def test_markers_cc_and_asks_keep_their_bounds() -> None:
    state = SeenState()
    for index in range(SEEN_MARKERS_MAX + 10):
        state.mark(_ticket(index), 1, NOW + index)
    for index in range(CC_MAX + 5):
        state.add("cc", {**_entry(index, NOW + index), "raised_by": PERSON})
    state.add("cc", {**_entry(999, NOW - CC_MAX_AGE_SECONDS - 1), "raised_by": PERSON})
    for index in range(ASKS_MAX + 1):
        state.add("asks", _entry(index, NOW + index))
    state.fit(NOW + 100)
    # The newest markers stay, and the floor rises to the newest one dropped.
    assert len(state.seen) == SEEN_MARKERS_MAX and _ticket(0) not in state.seen
    assert state.floor == NOW + 9
    assert state.is_read(_ticket(0), 99, NOW + 9) and not state.is_read(_ticket(0), 1, NOW + 10)
    assert state.cc[0]["ticket_id"] == _ticket(5)
    assert len(state.cc) == CC_MAX
    assert len(state.asks) == ASKS_MAX and state.asks_more
    # One entry per ticket: a newer one replaces it.
    state.add("asks", _entry(ASKS_MAX, NOW + 500))
    assert [entry["raised_at"] for entry in state.asks].count(NOW + 500) == 1
    assert len(state.asks) == ASKS_MAX
    # Withdrawals retain bounded generations without consuming live-ask capacity.
    for index in range(ASKS_MAX + 5):
        state.remove_ask(_ticket(index + 1000), index, NOW + index)
    state.fit(NOW + 100)
    assert len(state.asks) == ASKS_MAX
    assert len(state.withdrawn_asks) == ASKS_MAX
    assert _ticket(1000) not in state.withdrawn_asks
    assert SeenState.parse(state.serialized()) == state


def test_the_value_fits_its_size_dropping_markers_then_cc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = SeenState()
    for index in range(10):
        state.mark(_ticket(index), 1, NOW + index)
        state.add("cc", {**_entry(index, NOW + index), "position": 2, "raised_by": PERSON})
    state.add("asks", _entry(50, NOW))
    monkeypatch.setattr(seen, "SEEN_VALUE_MAX_BYTES", len(state.serialized()) - 100)
    state.fit(NOW)
    assert len(state.seen) < 10 and len(state.cc) == 10
    assert state.floor == NOW + 9 - len(state.seen)
    monkeypatch.setattr(seen, "SEEN_VALUE_MAX_BYTES", 400)
    state.fit(NOW)
    assert state.seen == {} and 0 < len(state.cc) < 10 and state.asks
    assert len(state.serialized()) <= 400


def test_marking_read_drops_the_cc_entries_read_past() -> None:
    state = SeenState()
    state.add("cc", {**_entry(1, NOW), "raised_by": PERSON})
    state.mark(_ticket(1), 0, NOW)
    assert state.cc and not state.read_past(_ticket(1), 1)
    state.mark(_ticket(1), 1, NOW)
    assert state.cc == [] and state.read_past(_ticket(1), 1)
    # A marker never moves back.
    state.mark(_ticket(1), 0, NOW + 1)
    assert state.seen[_ticket(1)] == (1, NOW + 1)
    # Fan-out can arrive in reverse commit order, even after a read marker.
    newer = {**_entry(1, NOW + 2), "position": 3, "raised_by": PERSON}
    older = {**_entry(1, NOW + 1), "position": 2, "raised_by": PERSON}
    state.add("cc", newer)
    state.add("cc", older)
    state.mark(_ticket(1), 2, NOW + 3)
    assert state.cc == [newer]
    state.mark(_ticket(1), 3, NOW + 4)
    state.add("cc", older)
    state.add("cc", newer)
    assert state.cc == []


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
        entry = {
            "ticket_id": _ticket(index + 10),
            "position": index,
            "raised_at": 2**40,
            "raised_by": "x",
        }
        try:
            barrier.wait(10)
            store.update(PERSON, projects[1], lambda state, _now: state.add("cc", entry))
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert sorted(entry["position"] for entry in store.get(PERSON, projects[1]).cc) == list(
        range(6)
    )

    assert store.delete_project(projects[0], [PERSON, "nobody@example.com"]) == 1
    assert "x" in store.get("other@example.com", projects[0]).seen
    assert [project for project, _ in store.boards(PERSON)[0]] == projects[1:]
    assert seen_key(projects[0]) == f"factory_seen:{projects[0]}"
