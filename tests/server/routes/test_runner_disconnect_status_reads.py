"""Runner-disconnect decisions share the saved-status reads of uncached sessions.

When a runner drops, each session relayed through it decides at grace expiry
whether the loss interrupted a turn, and the offline sweep decides again for each
session bound to it. A session whose status this replica never cached needs its
saved status. These tests drive :func:`_runner_disconnect_requires_failure` and the
sweep's pass against a real SQLite store and pin that the uncached sessions share
metadata reads instead of reading each full conversation, with every decision
unchanged.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import (
    _ACP_SUBAGENT_ID_LABEL_KEY,
    _intentional_stop_sessions,
    _RelayHandle,
    _RelayStatusSnapshot,
    _runner_relay_tasks,
    _session_status_cache,
)
from omnigent.server.schemas import ErrorDetail
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.debug_log_helpers import capture_debug_rows

_RELAY = "runner_disconnected_mid_turn"


@pytest.fixture()
def store(tmp_path: Path) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'omnigent.db'}")


class _Counted:
    """Wrap one store method to record each call's argument."""

    def __init__(self, read: Any) -> None:
        self.calls: list[Any] = []
        self._read = read
        self.error: Exception | None = None

    def __call__(self, arg: Any, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(list(arg) if isinstance(arg, list) else arg)
        if self.error is not None:
            raise self.error
        return self._read(arg, *args, **kwargs)


class _PerRelayProxy:
    """A store proxy like the one each managed relay gets: it forwards every attribute."""

    def __init__(self, inner: SqlAlchemyConversationStore) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _sessions(store: SqlAlchemyConversationStore, status: str | None, count: int) -> list[str]:
    ids = [store.create_conversation(runner_id="runner_a").id for _ in range(count)]
    if status is not None:
        for sid in ids:
            store.set_session_live_status(sid, status)
    for sid in ids:
        _session_status_cache.pop(sid, None)
    return ids


def _count(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> tuple[_Counted, _Counted]:
    activity = _Counted(store.get_session_activity)
    full = _Counted(store.get_conversation)
    monkeypatch.setattr(store, "get_session_activity", activity)
    monkeypatch.setattr(store, "get_conversation", full)
    return activity, full


async def _decide(store: Any, session_ids: list[str]) -> list[bool]:
    return list(
        await asyncio.gather(
            *(
                orchestration._runner_disconnect_requires_failure(sid, store, origin=_RELAY)
                for sid in session_ids
            )
        )
    )


@pytest.mark.asyncio
async def test_concurrent_uncached_decisions_share_one_status_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idle and failed sessions are decided from one shared read; others read as before."""
    idle = _sessions(store, "idle", 40)
    failed = _sessions(store, "failed", 5)
    running = _sessions(store, "running", 3)
    unset = _sessions(store, None, 4)
    missing = ["f" * 32]
    session_ids = [*idle, *failed, *running, *unset, *missing]

    # The per-session decisions, one read at a time.
    expected = [
        await orchestration._runner_disconnect_requires_failure(sid, store, origin=_RELAY)
        for sid in session_ids
    ]
    assert expected == [False] * 45 + [True] * 3 + [False] * 5

    activity, full = _count(store, monkeypatch)
    assert await _decide(store, session_ids) == expected
    assert [sorted(call) for call in activity.calls] == [sorted(session_ids)]
    # Only a mid-turn or unset status still reads the full conversation; a missing
    # row is settled by the shared read.
    assert sorted(full.calls) == sorted([*running, *unset])
    assert orchestration._session_activity_reads == {}


@pytest.mark.asyncio
async def test_a_relays_mid_turn_status_settles_from_the_shared_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relay's snapshot says who owns the turn, so a mid-turn status needs no full read."""
    parent = store.create_conversation(runner_id="runner_a").id
    owned = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent,
        runner_id="runner_a",
        labels={_ACP_SUBAGENT_ID_LABEL_KEY: "acp-child"},
    ).id
    store.set_session_live_status(owned, "running")
    _session_status_cache.pop(owned, None)
    running = _sessions(store, "running", 3)
    gate = asyncio.Event()
    relay = asyncio.ensure_future(gate.wait())
    try:
        for sid in [*running, owned]:
            conv = store.get_conversation(sid)
            assert conv is not None
            _runner_relay_tasks[sid] = _RelayHandle(
                "runner_a",
                relay,
                asyncio.Event(),
                status_snapshot=_RelayStatusSnapshot(
                    live_status="idle",
                    kind=conv.kind,
                    parent_conversation_id=conv.parent_conversation_id,
                    runner_id="runner_a",
                    host_id=conv.host_id,
                    updated_at=conv.updated_at,
                    parent_owned=sid == owned,
                ),
            )
        activity, full = _count(store, monkeypatch)
        # Interrupted turns fail; the native parent's own sub-agent is left to the parent.
        assert await _decide(store, [*running, owned]) == [True, True, True, False]
        assert [sorted(call) for call in activity.calls] == [sorted([*running, owned])]
        assert full.calls == []
    finally:
        for sid in [*running, owned]:
            _runner_relay_tasks.pop(sid, None)
        gate.set()
        await relay


@pytest.mark.asyncio
async def test_proxies_of_one_store_share_a_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each relay holding its own proxy of one store still shares the read."""
    session_ids = _sessions(store, "idle", 20)
    activity, full = _count(store, monkeypatch)
    proxies = [cast(ConversationStore, _PerRelayProxy(store)) for _ in session_ids]
    assert len({id(proxy) for proxy in proxies}) == len(proxies)
    assert {proxy.read_sharing_key for proxy in proxies} == {store.read_sharing_key}

    decisions = await asyncio.gather(
        *(
            orchestration._runner_disconnect_requires_failure(sid, proxy, origin=_RELAY)
            for sid, proxy in zip(session_ids, proxies, strict=True)
        )
    )

    assert list(decisions) == [False] * len(session_ids)
    assert [sorted(call) for call in activity.calls] == [sorted(session_ids)]
    assert full.calls == []


@pytest.mark.asyncio
async def test_a_failed_shared_read_falls_back_to_each_sessions_own_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable shared read leaves every decision to the per-session read."""
    idle = _sessions(store, "idle", 6)
    running = _sessions(store, "running", 2)
    activity, full = _count(store, monkeypatch)
    activity.error = ConnectionError("metadata database unavailable")

    assert await _decide(store, [*idle, *running]) == [False] * 6 + [True] * 2
    assert len(activity.calls) == 1
    assert sorted(full.calls) == sorted([*idle, *running])


@pytest.mark.asyncio
async def test_reads_of_different_workspaces_never_share_a_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared read runs in one workspace's scope, so each workspace gets its own."""
    session_ids = _sessions(store, "idle", 3)
    activity, _full = _count(store, monkeypatch)

    async def decide(workspace_id: int, session_id: str) -> bool:
        with workspace_scope(workspace_id):
            return await orchestration._runner_disconnect_requires_failure(
                session_id, store, origin=_RELAY
            )

    await asyncio.gather(
        *(decide(0, sid) for sid in session_ids), *(decide(42, sid) for sid in session_ids)
    )
    assert len(activity.calls) == 2
    assert all(sorted(call) == sorted(session_ids) for call in activity.calls)


def _count_jobs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    jobs: list[str] = []
    to_thread = asyncio.to_thread

    async def counting_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        jobs.append(getattr(func, "__name__", repr(func)))
        return await to_thread(func, *args, **kwargs)

    monkeypatch.setattr(orchestration.asyncio, "to_thread", counting_to_thread)
    return jobs


@pytest.mark.asyncio
async def test_a_large_shared_read_runs_in_bounded_batches(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A big runner's relays share reads of at most 200 ids, one executor job each."""
    session_ids = _sessions(store, "idle", 450)
    activity, full = _count(store, monkeypatch)
    jobs = _count_jobs(monkeypatch)

    assert await _decide(store, session_ids) == [False] * 450
    assert [len(call) for call in activity.calls] == [200, 200, 50]
    assert sorted(sid for call in activity.calls for sid in call) == sorted(session_ids)
    assert jobs == ["_read_session_activity_chunks"] * 3
    assert full.calls == []
    assert orchestration._session_activity_reads == {}


@pytest.mark.asyncio
async def test_a_read_arriving_mid_flight_waits_for_the_next_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read requested while one is in flight sees the status saved after its request."""
    first, later = _sessions(store, "idle", 2)
    store.set_session_live_status(later, "running")
    read = store.get_session_activity
    started = threading.Event()
    release = threading.Event()
    calls: list[list[str]] = []

    def held_activity(conversation_ids: list[str]) -> Any:
        calls.append(list(conversation_ids))
        found = read(conversation_ids)
        if len(calls) == 1:
            started.set()
            assert release.wait(10)
        return found

    monkeypatch.setattr(store, "get_session_activity", held_activity)
    first_read = asyncio.ensure_future(orchestration._shared_session_statuses(store, [first]))
    assert await asyncio.to_thread(started.wait, 10)
    # The later session goes idle after the first read started, then asks for its status.
    store.set_session_live_status(later, "idle")
    later_read = asyncio.ensure_future(orchestration._shared_session_statuses(store, [later]))
    await asyncio.sleep(0)
    release.set()

    first_status, later_status = await asyncio.gather(first_read, later_read)
    assert calls == [[first], [later]]
    assert first_status.lookup(first)[0] == later_status.lookup(later)[0] == "found"
    assert first_status.found[first].live_status == "idle"
    # The later read started after its request, so it saw the status saved before it.
    assert later_status.found[later].live_status == "idle"
    assert (
        await orchestration._runner_disconnect_requires_failure(later, store, origin=_RELAY)
        is False
    )


@pytest.mark.asyncio
async def test_a_cancelled_waiter_leaves_the_shared_read_to_the_others(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relay cancelled mid-read drops out; the others still get the shared result."""
    gone, kept = _sessions(store, "idle", 2)
    read = store.get_session_activity
    started = threading.Event()
    release = threading.Event()

    def held_activity(conversation_ids: list[str]) -> Any:
        started.set()
        assert release.wait(10)
        return read(conversation_ids)

    monkeypatch.setattr(store, "get_session_activity", held_activity)
    cancelled = asyncio.ensure_future(
        orchestration._runner_disconnect_requires_failure(gone, store, origin=_RELAY)
    )
    surviving = asyncio.ensure_future(
        orchestration._runner_disconnect_requires_failure(kept, store, origin=_RELAY)
    )
    assert await asyncio.to_thread(started.wait, 10)
    cancelled.cancel()
    release.set()

    assert await surviving is False
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert orchestration._session_activity_reads == {}
    activity, full = _count(store, monkeypatch)
    assert await _decide(store, [gone]) == [False]
    assert activity.calls == [[gone]]
    assert full.calls == []


@pytest.mark.asyncio
async def test_the_offline_sweep_reads_its_uncached_sessions_once(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep's serial pass prefetches its sessions' statuses in one shared read."""
    idle = _sessions(store, "idle", 25)
    convs = store.list_conversations_by_runner_id("runner_a")
    assert sorted(conv.id for conv in convs) == sorted(idle)
    activity, full = _count(store, monkeypatch)

    retry = await orchestration._mark_runner_sessions_offline_once(
        convs,
        ErrorDetail(code="runner_disconnected", message="The runner went away."),
        store,
        fail_idle_top_level=False,
        swept_at=int(time.time()),
    )

    assert retry == []
    assert [sorted(call) for call in activity.calls] == [sorted(idle)]
    assert full.calls == []
    assert all(_session_status_cache.get(sid) is None for sid in idle)


@pytest.mark.asyncio
async def test_a_large_sweep_reads_its_uncached_sessions_a_page_at_a_time(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep prefetches per page of 200 sessions, so each page's loop work is bounded."""
    idle = _sessions(store, "idle", 450)
    convs = store.list_conversations_by_runner_id("runner_a")
    activity, full = _count(store, monkeypatch)
    jobs = _count_jobs(monkeypatch)

    retry = await orchestration._mark_runner_sessions_offline_once(
        convs,
        ErrorDetail(code="runner_disconnected", message="The runner went away."),
        store,
        fail_idle_top_level=False,
        swept_at=int(time.time()),
    )

    assert retry == []
    assert activity.calls == [
        [conv.id for conv in convs[start : start + 200]] for start in (0, 200, 400)
    ]
    assert sorted(sid for call in activity.calls for sid in call) == sorted(idle)
    assert jobs == ["_read_session_activity_chunks"] * 3
    assert full.calls == []


@pytest.mark.asyncio
async def test_the_sweep_prefetches_only_sessions_it_decides_and_rereads_mid_turn(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipped sessions get no status read; a prefetched mid-turn status is read fresh."""
    idle = _sessions(store, "idle", 3)
    running = _sessions(store, "running", 2)
    stopped, relayed = _sessions(store, "idle", 2)
    _intentional_stop_sessions[stopped] = "runner_a"
    gate = asyncio.Event()
    relay = asyncio.ensure_future(gate.wait())
    _runner_relay_tasks[relayed] = _RelayHandle("runner_replacement", relay, asyncio.Event())
    convs = store.list_conversations_by_runner_id("runner_a")
    activity, full = _count(store, monkeypatch)
    try:
        retry = await orchestration._mark_runner_sessions_offline_once(
            convs,
            ErrorDetail(code="runner_disconnected", message="The runner went away."),
            store,
            fail_idle_top_level=False,
            swept_at=int(time.time()),
        )
        assert retry == []
        assert [sorted(call) for call in activity.calls] == [sorted([*idle, *running])]
        # The interrupted turns are failed from a status read after their ownership checks.
        assert set(running) <= set(full.calls)
        assert not set(full.calls) & {*idle, stopped, relayed}
        for sid in running:
            assert _session_status_cache.get(sid) == "failed"
        for sid in [*idle, relayed]:
            conv = store.get_conversation(sid)
            assert conv is not None and conv.live_status == "idle"
    finally:
        _intentional_stop_sessions.pop(stopped, None)
        _runner_relay_tasks.pop(relayed, None)
        for sid in [*idle, *running, stopped, relayed]:
            _session_status_cache.pop(sid, None)
        gate.set()
        await relay


@pytest.mark.asyncio
async def test_a_status_cached_after_the_prefetch_keeps_its_ownership_source(
    store: SqlAlchemyConversationStore,
) -> None:
    """Once the cache holds a status, the decision ignores the page's prefetched row."""
    (sid,) = _sessions(store, "idle", 1)
    snapshot = store.get_conversation(sid)
    assert snapshot is not None
    # The page prefetch saw the session rebound; a local status arrives before its decision.
    store.replace_runner_id(sid, "runner_b")
    prefetched = await orchestration._shared_session_statuses(store, [sid])
    assert prefetched.found[sid].runner_id == "runner_b"
    _session_status_cache[sid] = "idle"
    try:
        with capture_debug_rows("server") as rows:
            assert not await orchestration._runner_disconnect_requires_failure(
                sid,
                store,
                origin="runner_offline_sweep",
                snapshot=snapshot,
                prefetched=prefetched,
            )
    finally:
        _session_status_cache.pop(sid, None)

    decision = next(row for row in rows if row["event_name"] == "runner_disconnect_decision")
    attributes = cast(dict[str, Any], decision["attributes"])
    assert attributes["status_source"] == "cache"
    assert attributes["status_lookup"] == "not_needed"
    # Ownership comes from the sweep's snapshot, as for any cached status.
    assert attributes["runner_id"] == "runner_a"


@pytest.mark.asyncio
async def test_a_startup_failure_sweep_still_reads_each_conversation(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fail_idle_top_level`` decides from labels too, so it keeps the full read."""
    session_ids = _sessions(store, "idle", 3)
    activity, full = _count(store, monkeypatch)

    for sid in session_ids:
        conv = store.get_conversation(sid)
        assert conv is not None
        await orchestration._runner_disconnect_requires_failure(
            sid, store, origin="runner_offline_sweep", snapshot=conv, fail_idle_top_level=True
        )

    assert activity.calls == []
    assert full.calls.count(session_ids[0]) == 2  # the test's own read, then the decision's
