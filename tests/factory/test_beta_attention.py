"""Attention is idempotent, bounded per user and retained for 30 days."""

from __future__ import annotations

from dataclasses import replace

import pytest

from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore, day_of
from tests._helpers.statements import recorded_statements
from tests.factory.conftest import FakeClock


def _scope(store: SqlAlchemyBetaFactoryStore, user_id: str | None) -> str:
    scope = store.get_user_scope(user_id)
    assert scope is not None
    return scope


@pytest.fixture(autouse=True)
def writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(DOC_KINDS, "attention", replace(DOC_KINDS["attention"], burst=1000))


@pytest.mark.parametrize(
    "invalid",
    [
        {"generation": None},
        {"generation": "later"},
        {"generation": True},
        {"generation": -1},
        {"v": 2},
        {"message_id": None},
        {"status": None},
        {"project_id": None},
    ],
)
def test_repeated_turn_end_keeps_timestamp_and_expiry(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, invalid: dict
) -> None:
    assert store.put_attention(project, "alice", "session", "message1", "completed", generation=1)
    first = store.get_doc(_scope(store, "alice"), "attention", "session")
    assert first is not None and first.expires_day == day_of(clock.now) + 30
    clock.now += 86400
    assert not store.put_attention(project, "alice", "session", "message1", "failed", generation=1)
    assert store.get_doc(_scope(store, "alice"), "attention", "session") == first
    assert store.put_attention(project, "alice", "session", "message2", "failed", generation=2)
    changed = store.get_doc(_scope(store, "alice"), "attention", "session")
    assert changed is not None and changed.payload["message_id"] == "message2"
    assert changed.expires_day == day_of(clock.now) + 30
    assert not store.put_attention(
        project, "alice", "session", "message1", "completed", generation=1
    )
    assert store.get_doc(_scope(store, "alice"), "attention", "session") == changed
    assert store.put_doc(
        _scope(store, "alice"), "attention", "session", {**changed.payload, **invalid}
    )
    assert store.put_attention(project, "alice", "session", "message2", "failed", generation=2)
    assert store.put_attention(project, "alice", "session", "message3", "completed", generation=3)
    repaired = store.get_doc(_scope(store, "alice"), "attention", "session")
    assert repaired is not None and repaired.payload["message_id"] == "message3"


def test_cap_evicts_oldest_across_projects_but_not_other_users(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    other_project = "a" * 32
    for n in range(500):
        assert store.put_attention(project, "alice", f"session{n}", "m", "completed", generation=1)
        if n >= 2:
            clock.now += 1
    assert store.put_attention(project, "bob", "session0", "m", "completed", generation=1)
    # An existing session can be refreshed while the inbox is full.
    assert store.put_attention(project, "alice", "session0", "new", "completed", generation=2)
    clock.now += 1
    assert store.put_attention(other_project, "alice", "extra", "m", "completed", generation=1)
    assert store.get_doc(_scope(store, "alice"), "attention", "session1") is None
    assert store.get_doc(_scope(store, "alice"), "attention", "session2") is not None
    assert store.put_attention(other_project, "alice", "extra2", "m", "completed", generation=1)
    assert store.get_doc(_scope(store, "alice"), "attention", "session2") is None
    assert store.get_doc(_scope(store, "alice"), "attention", "session0") is not None
    assert store.get_doc(_scope(store, "bob"), "attention", "session0") is not None
    keys = []
    after = None
    while True:
        page = store.list_docs(_scope(store, "alice"), "attention", after=after, limit=100)
        keys.extend(doc.key for doc in page.items)
        after = page.next_cursor
        if after is None:
            break
    assert len(keys) == 500 and "extra" in keys


def test_ttl_purge_frees_the_entry(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    assert store.put_attention(project, None, "session", "message", "completed", generation=1)
    clock.now += 31 * 86400
    assert store.purge_steps()[0]().deleted == 1
    assert store.get_doc(_scope(store, None), "attention", "session") is None
    assert store.put_attention(project, None, "session", "message", "completed", generation=1)


def test_closed_project_makes_no_attention_statement(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str], db_uri: str
) -> None:
    closed.add(project)
    with recorded_statements(engines=[get_or_create_engine(db_uri), store._engine]) as statements:
        assert not store.put_attention(
            project, "alice", "session", "message", "completed", generation=1
        )
    assert statements == []
