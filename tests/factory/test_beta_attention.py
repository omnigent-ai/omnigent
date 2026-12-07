"""Attention is idempotent, bounded per user and retained for 30 days."""

from __future__ import annotations

from dataclasses import replace

import pytest

from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import (
    BetaRateLimitError,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock


def _scope(store: SqlAlchemyBetaFactoryStore, user_id: str | None) -> str:
    scope = store.get_user_scope(user_id)
    assert scope is not None
    return scope


def test_repeated_turn_end_keeps_timestamp_and_expiry(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    assert store.put_attention(project, "alice", "session", "message1", "completed")
    first = store.get_doc(_scope(store, "alice"), "attention", "session")
    assert first is not None and first.expires_day == day_of(clock.now) + 30
    assert store.clear_attention("alice", "session", "message1")
    cleared = store.get_doc(_scope(store, "alice"), "attention", "session")
    assert cleared is not None and cleared.payload["pending"] is False
    assert cleared.updated_at == first.updated_at and cleared.expires_day == first.expires_day
    clock.now += 86400
    assert not store.put_attention(project, "alice", "session", "message1", "failed")
    assert store.get_doc(_scope(store, "alice"), "attention", "session") == cleared
    assert store.put_attention(project, "alice", "session", "message2", "failed")
    changed = store.get_doc(_scope(store, "alice"), "attention", "session")
    assert changed is not None and changed.payload["message_id"] == "message2"
    assert changed.expires_day == day_of(clock.now) + 30
    assert changed.payload["pending"] is True
    assert not store.clear_attention("alice", "session", "message1")
    assert store.get_doc(_scope(store, "alice"), "attention", "session") == changed
    # Concurrent callbacks must not lose new input or replay consumed input after eviction.
    key = "raced:" + "a" * 32

    def progress(boundary: int) -> dict[str, int | str | None]:
        return {
            "v": 1,
            "completed": boundary,
            "target": boundary,
            "before": None,
            "status": "completed",
            "queued_target": boundary,
            "queued_status": "completed",
        }

    assert store.put_attention(
        project,
        "alice",
        "raced",
        "old",
        "completed",
        before_position=10,
        scan=(key, None, progress(10), 1),
    )
    assert store.put_attention(
        project,
        "alice",
        "raced",
        "latest",
        "completed",
        before_position=20,
        scan=(key, None, progress(20), 11),
    )
    assert store.clear_attention("alice", "raced", "latest")
    assert store.delete_doc(_scope(store, "alice"), "attention", "raced")
    assert not store.put_attention(
        project,
        "alice",
        "raced",
        "old",
        "completed",
        before_position=10,
        scan=(key, None, progress(10), 1),
    )
    assert store.get_doc(_scope(store, "alice"), "attention", "raced") is None
    assert store.get_doc(project, "attention_cursor", key).payload["completed"] == 20
    base = progress(100)
    assert not store.put_attention(
        project,
        "alice",
        "ranged",
        None,
        "completed",
        scan=("ranged:" + "a" * 32, None, base, None),
    )
    first = {**progress(100), "target": 3000, "before": 2000, "queued_target": 3000}
    second = {**progress(100), "target": 2500, "before": 1500, "queued_target": 2500}
    for saved in (first, second):
        store.put_attention(
            project,
            "alice",
            "ranged",
            None,
            "completed",
            scan=("ranged:" + "a" * 32, base, saved, None),
        )
    merged = store.get_doc(project, "attention_cursor", "ranged:" + "a" * 32).payload
    assert (merged["completed"], merged["target"], merged["before"]) == (100, 3000, 1500)


def test_cap_evicts_oldest_across_projects_but_not_other_users(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DOC_KINDS["attention"].cap == 500
    monkeypatch.setitem(DOC_KINDS, "attention", replace(DOC_KINDS["attention"], burst=1000))
    other_project = "a" * 32
    for n in range(500):
        assert store.put_attention(project, "alice", f"session{n}", "m", "completed")
        clock.now += 1
    assert store.put_attention(project, "bob", "session0", "m", "completed")
    # An existing session can be refreshed while the inbox is full.
    assert store.put_attention(project, "alice", "session0", "new", "completed")
    clock.now += 1
    assert store.put_attention(other_project, "alice", "extra", "m", "completed")
    assert store.get_doc(_scope(store, "alice"), "attention", "session1") is None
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


@pytest.mark.parametrize("kind", ["attention", "attention_cursor", "cursor-total"])
def test_ttl_purge_frees_the_entry(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if kind != "attention":
        # Cursor expiry bounds live-session storage; refused inserts must leave capacity intact.
        cap = {"project_total_cap": 1} if kind == "cursor-total" else {"cap": 1}
        kind = "attention_cursor"
        monkeypatch.setitem(DOC_KINDS, kind, replace(DOC_KINDS[kind], **cap))
        monkeypatch.setitem(DOC_KINDS, "attention", replace(DOC_KINDS["attention"], cap=1))
        key = "session:" + "a" * 32
        progress = {"v": 1, "completed": 10, "target": 10, "before": None, "status": "completed"}
        assert not store.put_attention(
            project, None, "session", None, "completed", scan=(key, None, progress, None)
        )
        cursor = store.get_doc(project, kind, key)
        assert cursor.expires_day == day_of(clock.now) + 30
        notified = store.put_attention(
            project,
            None,
            "other",
            "new-human",
            "completed",
            scan=("other:" + "a" * 32, None, progress, 5),
        )
        assert store.get_doc(project, kind, "other:" + "a" * 32) is None
        # Clear and real eviction must not let a refused cursor replay the same completion.
        assert store.clear_attention(None, "other", "new-human") == notified
        clock.now += 1
        assert store.put_attention(project, None, "newer", "another-human", "completed")
        assert store.get_doc(_scope(store, None), "attention", "other") is None
        assert not store.put_attention(
            project,
            None,
            "other",
            "new-human",
            "completed",
            scan=("other:" + "a" * 32, None, progress, 5),
        )
        assert store.get_doc(_scope(store, None), "attention", "other") is None
        assert store.put_doc(project, "mandate_proposal", "a" * 32, {"v": 1})
        assert not notified
        clock.now += 31 * 86400
        assert store.purge_steps()[0]().deleted >= 1
        assert store.get_doc(project, kind, key) is None
        return
    assert store.put_attention(project, None, "session", "message", "completed")
    clock.now += 31 * 86400
    assert store.purge_steps()[0]().deleted >= 1
    assert store.get_doc(_scope(store, None), "attention", "session") is None
    assert store.put_attention(project, None, "session", "message", "completed")


def test_closed_project_makes_no_attention_statement(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str], db_uri: str
) -> None:
    closed.add(project)
    with recorded_statements(engines=[get_or_create_engine(db_uri), store._engine]) as statements:
        assert not store.put_attention(project, "alice", "session", "message", "completed")
    assert statements == []


def test_clear_batches_respect_limits_without_starving_completions(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    # Clearing a full Inbox crosses the real burst; deferred markers must remain retryable.
    markers = [(f"session{n:02}", f"message{n}") for n in range(50)]
    for sid, mid in markers:
        assert store.put_attention(project, "alice", sid, mid, "completed")
        clock.now += 1
    clock.now += 10
    cleared, deferred = store.clear_attention_batch("alice", markers)
    assert cleared == markers[:20] and deferred == markers[20:]
    assert store.put_attention(project, "alice", "fresh", "new", "completed")
    assert store.clear_attention_batch("alice", deferred) == ([], deferred)
    with pytest.raises(BetaRateLimitError):
        store.clear_attention("alice", *deferred[0])
    with pytest.raises(BetaStoreError, match="100"):
        store.clear_attention_batch("alice", markers * 3)
    clock.now += 10
    cleared, deferred = store.clear_attention_batch("alice", deferred)
    assert cleared == markers[20:40] and deferred == markers[40:]
    clock.now += 5
    assert store.clear_attention_batch("alice", deferred) == (markers[40:], [])
    for sid, _ in markers:
        assert store.get_doc(_scope(store, "alice"), "attention", sid).payload["pending"] is False
