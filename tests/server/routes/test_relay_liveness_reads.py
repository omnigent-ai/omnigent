"""Relays that lose one runner share their runner-liveness reads.

When a runner drops, every session relayed through it checks its stored binding
at the loss and again when the disconnect grace expires. These tests drive the two
relay checks (:func:`_relay_session_rebound` and :func:`_relay_runner_live_elsewhere`)
against a real SQLite store and pin that concurrent checks share one store call,
with each session's answer, and each lookup failure, unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.server import session_live_state
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_LOGGER = "omnigent.server.routes._sessions.orchestration"


@pytest.fixture()
def store(tmp_path: Path) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'omnigent.db'}")


class _CountingBatch:
    """Wrap the store's batch read to record each call's ids."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self.calls: list[list[str]] = []
        self._read = store.get_runner_liveness_many
        self.gate: threading.Event | None = None
        self.started = threading.Event()

    def __call__(self, conversation_ids: Any) -> Any:
        self.calls.append(list(conversation_ids))
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        return self._read(conversation_ids)


def _bind_sessions(store: SqlAlchemyConversationStore) -> tuple[list[str], str]:
    """Sessions in each binding state the relay checks tell apart, plus a missing id."""
    on_a = [store.create_conversation(runner_id="runner_a").id for _ in range(30)]
    on_b = [store.create_conversation(runner_id="runner_b").id for _ in range(10)]
    unbound = [store.create_conversation().id for _ in range(5)]
    return [*on_a, *on_b, *unbound], "f" * 32


@pytest.mark.asyncio
async def test_concurrent_relay_checks_share_one_read_with_unchanged_answers(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each session gets the answer its own read gave, from one batch call per check."""
    session_ids, missing = _bind_sessions(store)
    session_ids.append(missing)
    # runner_a heartbeats from another replica; runner_b's stamp is unknown here.
    store.touch_runner_liveness(["runner_a"], int(time.time()))
    monkeypatch.setattr(session_live_state, "last_liveness_stamp", lambda _runner_id: 1)

    # One at a time, every read is a lone single-row lookup: the old per-session answers.
    sequential_rebound = [
        await orchestration._relay_session_rebound(sid, store, "runner_a") for sid in session_ids
    ]
    sequential_live = [
        await orchestration._relay_runner_live_elsewhere(sid, store) for sid in session_ids
    ]
    assert sequential_rebound.count(True) == 10
    assert sequential_live.count(True) == 30

    batch = _CountingBatch(store)
    monkeypatch.setattr(store, "get_runner_liveness_many", batch)
    rebound = await asyncio.gather(
        *(orchestration._relay_session_rebound(sid, store, "runner_a") for sid in session_ids)
    )
    live = await asyncio.gather(
        *(orchestration._relay_runner_live_elsewhere(sid, store) for sid in session_ids)
    )

    assert list(rebound) == sequential_rebound
    assert list(live) == sequential_live
    assert [sorted(call) for call in batch.calls] == [sorted(session_ids)] * 2
    assert orchestration._liveness_reads == {}


@pytest.mark.asyncio
async def test_reads_requested_during_a_read_share_the_next_one_and_see_later_state(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read in flight answers only the requests made before it started."""
    first = store.create_conversation(runner_id="runner_a").id
    later = [store.create_conversation(runner_id="runner_a").id for _ in range(5)]
    batch = _CountingBatch(store)
    batch.gate = threading.Event()
    monkeypatch.setattr(store, "get_runner_liveness_many", batch)
    single_reads: list[str] = []
    read_one = store.get_runner_liveness

    def gated_single(conversation_id: str) -> Any:
        # Read, then hold the result until the test releases it.
        single_reads.append(conversation_id)
        liveness = read_one(conversation_id)
        batch.started.set()
        assert batch.gate is not None and batch.gate.wait(10)
        return liveness

    monkeypatch.setattr(store, "get_runner_liveness", gated_single)

    first_check = asyncio.ensure_future(
        orchestration._relay_session_rebound(first, store, "runner_a")
    )
    assert await asyncio.to_thread(batch.started.wait, 10)
    later_checks = [
        asyncio.ensure_future(orchestration._relay_session_rebound(sid, store, "runner_a"))
        for sid in [*later, first]
    ]
    await asyncio.sleep(0.05)
    # Every session moves to runner_b after the first read started, before the second.
    for sid in [first, *later]:
        store.replace_runner_id(sid, "runner_b")
    batch.started.clear()
    batch.gate.set()

    assert await first_check is False
    assert await asyncio.gather(*later_checks) == [True] * 6
    # A lone request keeps the single-row read; the six queued meanwhile share one batch.
    assert single_reads == [first]
    assert [sorted(call) for call in batch.calls] == [sorted([*later, first])]


@pytest.mark.asyncio
async def test_a_failed_shared_read_fails_each_check_like_its_own_read(
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every session logs its own lookup failure with the original, unaccumulated traceback."""
    session_ids = [store.create_conversation(runner_id="runner_a").id for _ in range(20)]

    def unavailable(conversation_ids: Any) -> Any:
        raise ConnectionError("metadata database unavailable")

    monkeypatch.setattr(store, "get_runner_liveness_many", unavailable)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        rebound = await asyncio.gather(
            *(orchestration._relay_session_rebound(sid, store, "runner_a") for sid in session_ids)
        )
        live = await asyncio.gather(
            *(orchestration._relay_runner_live_elsewhere(sid, store) for sid in session_ids)
        )

    assert rebound == [False] * 20
    assert live == [False] * 20
    binding = [r for r in caplog.records if "runner binding lookup failed" in r.getMessage()]
    liveness = [r for r in caplog.records if "runner liveness lookup failed" in r.getMessage()]
    assert sorted(r.session_id for r in binding) == sorted(session_ids)
    assert sorted(r.session_id for r in liveness) == sorted(session_ids)
    depths = set()
    for record in [*binding, *liveness]:
        assert record.exc_info is not None
        error = record.exc_info[1]
        assert isinstance(error, ConnectionError)
        depths.add(len(traceback.extract_tb(record.exc_info[2])))
    # Re-raising the shared error must not grow its traceback per session.
    assert len(depths) <= 2, depths


@pytest.mark.asyncio
async def test_reads_of_different_workspaces_never_share_a_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared read runs in one workspace's scope, so each workspace gets its own."""
    session_ids = [store.create_conversation(runner_id="runner_a").id for _ in range(3)]
    batch = _CountingBatch(store)
    monkeypatch.setattr(store, "get_runner_liveness_many", batch)

    async def check(workspace_id: int, session_id: str) -> bool:
        with workspace_scope(workspace_id):
            return await orchestration._relay_session_rebound(session_id, store, "runner_b")

    default_ws = await asyncio.gather(
        *(check(0, sid) for sid in session_ids), *(check(42, sid) for sid in session_ids)
    )

    # The rows live in workspace 0; workspace 42 sees none of them.
    assert default_ws == [True] * 3 + [False] * 3
    assert [sorted(call) for call in batch.calls] == [sorted(session_ids)] * 2


@pytest.mark.asyncio
async def test_a_cancelled_check_leaves_the_shared_read_to_the_others(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_ids = [store.create_conversation(runner_id="runner_b").id for _ in range(4)]
    batch = _CountingBatch(store)
    batch.gate = threading.Event()
    monkeypatch.setattr(store, "get_runner_liveness_many", batch)
    checks = [
        asyncio.ensure_future(orchestration._relay_session_rebound(sid, store, "runner_a"))
        for sid in session_ids
    ]
    assert await asyncio.to_thread(batch.started.wait, 10)
    checks[0].cancel()
    batch.gate.set()

    assert await asyncio.gather(*checks[1:]) == [True] * 3
    with pytest.raises(asyncio.CancelledError):
        await checks[0]
    assert len(batch.calls) == 1


@pytest.mark.asyncio
async def test_one_sessions_failed_read_leaves_the_others_their_answers(
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A store reading each id on its own fails only the session whose read failed."""
    broken = store.create_conversation(runner_id="runner_a").id
    moved = store.create_conversation(runner_id="runner_b").id

    class _MappedIds(SqlAlchemyConversationStore):
        def get_runner_liveness(self, conversation_id: str) -> Any:
            if conversation_id == broken:
                raise LookupError("mapping unavailable for this session")
            return super().get_runner_liveness(conversation_id)

    monkeypatch.setattr(store, "__class__", _MappedIds)
    independent = [
        await orchestration._relay_session_rebound(sid, store, "runner_a")
        for sid in (broken, moved)
    ]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        concurrent = await asyncio.gather(
            *(
                orchestration._relay_session_rebound(sid, store, "runner_a")
                for sid in (broken, moved)
            )
        )

    assert independent == [False, True]
    assert list(concurrent) == independent
    failures = [r for r in caplog.records if "runner binding lookup failed" in r.getMessage()]
    assert [r.session_id for r in failures] == [broken]
    assert failures[0].exc_info is not None
    assert isinstance(failures[0].exc_info[1], LookupError)


@pytest.mark.asyncio
async def test_a_large_shared_read_answers_its_sessions_across_loop_passes(
    store: SqlAlchemyConversationStore,
) -> None:
    """Handing out one read's answers yields to other tasks between bounded portions."""
    session_ids = [store.create_conversation(runner_id="runner_a").id for _ in range(250)]
    passes = 0
    stop = False

    async def count_passes() -> None:
        nonlocal passes
        while not stop:
            passes += 1
            await asyncio.sleep(0)

    async def check(session_id: str) -> tuple[Any, int]:
        liveness = await orchestration._read_runner_liveness(store, session_id)
        return liveness, passes

    counter = asyncio.ensure_future(count_passes())
    try:
        results = await asyncio.gather(*(check(sid) for sid in session_ids))
    finally:
        stop = True
        await counter

    assert [liveness for liveness, _ in results] == [("runner_a", None)] * 250
    # 250 answers, 100 per pass: other tasks run at least twice while they go out.
    assert len({seen for _, seen in results}) >= 3


@pytest.mark.asyncio
async def test_relay_checks_of_id_aliases_get_their_own_reads_answers(
    store: SqlAlchemyConversationStore,
) -> None:
    """A session asked for by a dashed, uppercase or prefixed id gets its single read's answer."""
    moved = store.create_conversation(runner_id="runner_b").id
    kept = store.create_conversation(runner_id="runner_a").id
    session_ids = [
        str(uuid.UUID(moved)),
        moved.upper(),
        f"conv_{moved}",
        str(uuid.UUID(kept)).upper(),
        kept,
    ]
    sequential = [
        await orchestration._relay_session_rebound(sid, store, "runner_a") for sid in session_ids
    ]
    concurrent = await asyncio.gather(
        *(orchestration._relay_session_rebound(sid, store, "runner_a") for sid in session_ids)
    )

    assert sequential == [True, True, True, False, False]
    assert list(concurrent) == sequential


class _RejectsOneSubmit(ThreadPoolExecutor):
    """A default executor that cannot start a worker for its next submission."""

    def __init__(self) -> None:
        super().__init__(max_workers=4)
        self.rejections = 1

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        if self.rejections:
            self.rejections -= 1
            raise RuntimeError("can't start new thread")
        return super().submit(fn, *args, **kwargs)


@pytest.mark.asyncio
async def test_an_executor_rejection_fails_each_check_like_its_own_read(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    """A read the executor refuses fails each check with its warning, and later reads still run."""
    session_ids = [store.create_conversation(runner_id="runner_b").id for _ in range(250)]
    loop = asyncio.get_running_loop()
    executor = _RejectsOneSubmit()
    loop.set_default_executor(executor)
    passes = 0
    stop = False

    async def count_passes() -> None:
        nonlocal passes
        while not stop:
            passes += 1
            await asyncio.sleep(0)

    async def check(session_id: str) -> tuple[bool, int]:
        rebound = await orchestration._relay_session_rebound(session_id, store, "runner_a")
        return rebound, passes

    counter = asyncio.ensure_future(count_passes())
    try:
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            rejected = await asyncio.gather(*(check(sid) for sid in session_ids))
    finally:
        stop = True
        await counter
    retried = await asyncio.gather(
        *(orchestration._relay_session_rebound(sid, store, "runner_a") for sid in session_ids)
    )

    assert executor.rejections == 0
    assert [rebound for rebound, _ in rejected] == [False] * 250
    # The failures go out 100 per loop pass too, not in one step.
    assert len({seen for _, seen in rejected}) >= 3
    failures = [r for r in caplog.records if "runner binding lookup failed" in r.getMessage()]
    assert sorted(r.session_id for r in failures) == sorted(session_ids)
    assert all(
        r.exc_info is not None and isinstance(r.exc_info[1], RuntimeError) for r in failures
    )
    assert retried == [True] * 250
    assert orchestration._liveness_reads == {}


class _RequestBoundProxy:
    """A per-relay store proxy: forwards attributes to one shared store, like a request lease."""

    def __init__(self, inner: SqlAlchemyConversationStore, *, ended: bool = False) -> None:
        self._inner = inner
        self.ended = ended
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def bound_call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if self.ended:
                raise PermissionError("request context ended")
            return attr(*args, **kwargs)

        return bound_call


@pytest.mark.asyncio
async def test_relays_holding_separate_proxies_of_one_store_share_a_read(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sharing key is the wrapped store's, so per-relay proxies still share one call."""
    session_ids = [store.create_conversation(runner_id="runner_b").id for _ in range(8)]
    batch = _CountingBatch(store)
    monkeypatch.setattr(store, "get_runner_liveness_many", batch)
    proxies = [_RequestBoundProxy(store) for _ in session_ids]
    assert len({proxy.read_sharing_key for proxy in proxies}) == 1
    assert proxies[0].read_sharing_key == store.read_sharing_key

    rebound = await asyncio.gather(
        *(
            orchestration._relay_session_rebound(sid, proxy, "runner_a")  # type: ignore[arg-type]
            for sid, proxy in zip(session_ids, proxies, strict=True)
        )
    )

    assert rebound == [True] * 8
    assert [sorted(call) for call in batch.calls] == [sorted(session_ids)]
    # The shared read ran through one relay's proxy, under its context.
    assert sum(len(proxy.calls) for proxy in proxies) == 1


@pytest.mark.asyncio
async def test_a_shared_read_failing_through_one_proxy_lets_the_others_read_on_their_own(
    store: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure that may be the reader's own context gives the other relays their own reads."""
    session_ids = [store.create_conversation(runner_id="runner_b").id for _ in range(5)]
    # The first relay's request context has ended; the others' are live.
    proxies = [_RequestBoundProxy(store, ended=True)]
    proxies += [_RequestBoundProxy(store) for _ in session_ids[1:]]

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        rebound = await asyncio.gather(
            *(
                orchestration._relay_session_rebound(sid, proxy, "runner_a")  # type: ignore[arg-type]
                for sid, proxy in zip(session_ids, proxies, strict=True)
            )
        )

    # Only the relay whose own context ended fails its check; the others see the move.
    assert rebound == [False, True, True, True, True]
    failed = [r for r in caplog.records if "runner binding lookup failed" in r.getMessage()]
    assert [r.session_id for r in failed] == [session_ids[0]]
    assert proxies[0].calls == ["get_runner_liveness_many"]
    assert all(proxy.calls == ["get_runner_liveness"] for proxy in proxies[1:])
