"""Asking for a working-copy capture, joining the one running, and following it to its end."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.workspace_git import snapshot_capture, snapshot_store, snapshot_subscriptions
from omnigent.host.workspace_git.runner import GitError, GitProblem, GitRepository
from omnigent.host.workspace_git.snapshot_capture import HeadMoved, WorkingCopySnapshots
from omnigent.host.workspace_git.snapshot_store import SnapshotStores
from omnigent.host.workspace_git.snapshot_subscriptions import (
    CaptureHandle,
    CapturePhase,
    CaptureProblem,
    CaptureUpdate,
    Subscription,
)
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _discover, _git, _repository
from tests.host.test_workspace_snapshot_capture import stores

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stores use POSIX locks")

__all__ = ["stores"]  # the fixture, shared with the capture tests

_PHASES = [
    CapturePhase.QUEUED,
    CapturePhase.READING_HEAD,
    CapturePhase.SCANNING,
    CapturePhase.RECORDING,
    CapturePhase.PUBLISHING,
    CapturePhase.DONE,
]


class _Gate:
    """Holds each capture before it starts until released, counting them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held: list[asyncio.Event] = []
        self.holding = True
        real = snapshot_capture.capture

        async def gated(*args: Any, **kwargs: Any) -> Any:
            event = asyncio.Event()
            self.held.append(event)
            if self.holding:
                await event.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(snapshot_capture, "capture", gated)

    @property
    def runs(self) -> int:
        return len(self.held)

    async def started(self, runs: int) -> None:
        await poll_until_async(lambda: self.runs >= runs, timeout_s=30)

    def release_run(self, run: int) -> None:
        self.held[run - 1].set()

    def release(self) -> None:
        self.holding = False
        for event in self.held:
            event.set()


async def _collect(handle: CaptureHandle) -> list[CaptureUpdate]:
    """Every message until the stream ends, failing rather than waiting on a held capture."""

    async def collect() -> list[CaptureUpdate]:
        return [update async for update in handle.updates()]

    return await asyncio.wait_for(collect(), 15)


def _following(handle: CaptureHandle) -> asyncio.Future[list[CaptureUpdate]]:
    return asyncio.ensure_future(_collect(handle))


async def _edited(tmp_path: Path) -> tuple[Path, GitRepository]:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    return root, await _discover(root)


async def test_callers_asking_during_a_capture_join_it_and_share_its_result(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)

    first = _following(await snapshots.request_capture(checkout, root))
    await gate.started(1)
    second = _following(await snapshots.request_capture(checkout, root))
    snapshots.latest(checkout, root)  # a listing's background request joins too
    gate.release()
    started, joined = await first, await second

    assert gate.runs == 1
    assert [update.phase for update in started] == _PHASES
    assert not any(update.joined for update in started)
    assert all(update.joined for update in joined) and joined[-1].phase is CapturePhase.DONE
    published = snapshots.published(checkout)
    assert published is not None and published.commit is not None
    assert started[-1].snapshot == joined[-1].snapshot == published
    assert started[-1].capture_id == joined[-1].capture_id
    assert snapshots._checkouts[checkout.top_level].subscriptions == []


async def test_a_caller_who_staged_a_change_mid_capture_follows_one_more_capture(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)
    first = _following(await snapshots.request_capture(checkout, root))
    await gate.started(1)
    unchanged = _following(await snapshots.request_capture(checkout, root))
    (root / "b.txt").write_text("new\n")
    _git(root, "add", "b.txt")
    staged = _following(await snapshots.request_capture(checkout, root))

    gate.release_run(1)
    await gate.started(2)
    later = _following(await snapshots.request_capture(checkout, root))  # same index again
    (root / "c.txt").write_text("newer\n")
    _git(root, "add", "c.txt")
    after_second = _following(await snapshots.request_capture(checkout, root))
    gate.release()

    one, same, follow, during, third = [
        await each for each in (first, unchanged, staged, later, after_second)
    ]
    assert one[-1].capture_id == same[-1].capture_id
    assert follow[-1].capture_id != one[-1].capture_id
    assert follow[-1].capture_id == during[-1].capture_id  # it ends with the follow-up
    assert third[-1].capture_id not in (one[-1].capture_id, follow[-1].capture_id)
    assert all(each[-1].phase is CapturePhase.DONE for each in (one, follow, third))
    assert not any(each[-1].reused for each in (one, same, follow, during, third))
    assert gate.runs == 3


async def test_a_caller_whose_head_moved_mid_capture_follows_one_more_capture(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEAD moves without the index changing, after the running capture has read HEAD."""
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    read_head, release = asyncio.Event(), asyncio.Event()
    real = snapshot_capture.capture
    runs = []

    async def after_reading_head(*args: Any, **kwargs: Any) -> Any:
        runs.append(1)
        if len(runs) == 1:
            kwargs["on_head"](_git(root, "rev-parse", "HEAD").strip())
            read_head.set()
            await release.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(snapshot_capture, "capture", after_reading_head)
    first = _following(await snapshots.request_capture(checkout, root))
    await asyncio.wait_for(read_head.wait(), 10)
    same_head = _following(await snapshots.request_capture(checkout, root))
    tree = _git(root, "rev-parse", "HEAD^{tree}").strip()
    moved = _git(root, "commit-tree", tree, "-p", "HEAD", "-m", "moved").strip()
    _git(root, "update-ref", "HEAD", moved)  # the index file stays as it was
    head_moved = _following(await snapshots.request_capture(checkout, root))
    release.set()

    one, same, follow = [(await each)[-1] for each in (first, same_head, head_moved)]
    assert one.capture_id == same.capture_id
    assert follow.capture_id != one.capture_id and follow.phase is CapturePhase.DONE
    assert follow.snapshot is not None and follow.snapshot.head == moved
    assert len(runs) == 2


async def test_a_final_update_queued_at_the_stream_limit_arrives_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader paused past the limit while the capture finished: it gets the end as is."""
    now = [100.0]
    monkeypatch.setattr(snapshot_subscriptions.time, "monotonic", lambda: now[0])
    subscription = Subscription(None, None, joined=False)
    handle = CaptureHandle(subscription)
    subscription.put(CaptureUpdate("1", CapturePhase.QUEUED))
    stream = handle.updates()
    assert (await anext(stream)).phase is CapturePhase.QUEUED

    subscription.put(CaptureUpdate("1", CapturePhase.PUBLISHING))
    subscription.put(CaptureUpdate("1", CapturePhase.DONE))
    now[0] += snapshot_subscriptions.STREAM_LIMIT_S + 1
    rest = [update async for update in stream]

    assert [(each.phase, each.still_running) for each in rest] == [
        (CapturePhase.PUBLISHING, False),
        (CapturePhase.DONE, False),
    ]


@pytest.mark.parametrize("final", [CapturePhase.DONE, CapturePhase.FAILED])
async def test_a_capture_ending_as_a_heartbeat_wait_runs_out_ends_the_stream_once(
    monkeypatch: pytest.MonkeyPatch, final: CapturePhase
) -> None:
    """The wait for a message ran out, then the capture ended before the reader went on."""
    subscription = Subscription(None, None, joined=False)
    handle = CaptureHandle(subscription)
    subscription.put(CaptureUpdate("1", CapturePhase.QUEUED))
    real_wait_for = asyncio.wait_for
    waits = []

    async def runs_out_as_the_capture_ends(waiting: Any, timeout: float) -> Any:
        waits.append(timeout)
        if len(waits) != 2:
            return await real_wait_for(waiting, timeout)
        waiting.close()
        subscription.put(CaptureUpdate("1", final))
        raise TimeoutError

    monkeypatch.setattr(snapshot_subscriptions.asyncio, "wait_for", runs_out_as_the_capture_ends)
    phases = [update.phase async for update in handle.updates()]

    assert phases == [CapturePhase.QUEUED, final]


async def test_a_caller_who_leaves_never_stops_the_capture(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)
    handle = await snapshots.request_capture(checkout, root)
    stream = handle.updates()
    assert (await anext(stream)).phase is CapturePhase.QUEUED

    await stream.aclose()  # type: ignore[attr-defined]
    gate.release()

    assert snapshots._checkouts[checkout.top_level].subscriptions == []
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)
    assert snapshots.published(checkout) is not None


def test_a_caller_who_reads_slowly_keeps_the_newest_progress_and_the_result() -> None:
    subscription = Subscription(None, None, joined=False)
    phases = [CapturePhase.QUEUED, CapturePhase.SCANNING] * 5 + [CapturePhase.RECORDING]

    for phase in [*phases, CapturePhase.DONE, CapturePhase.FAILED]:
        subscription.put(CaptureUpdate("1", phase))

    kept = []
    while not subscription.queue.empty():
        kept.append(subscription.queue.get_nowait().phase)
    assert len(kept) == snapshot_subscriptions._QUEUE_SIZE == 8
    assert kept == [*phases[-7:], CapturePhase.DONE]  # nothing goes in after the end


def _refuse_git(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a reused answer ran Git")

    monkeypatch.setattr(GitRepository, "run_unchecked", refuse)
    monkeypatch.setattr(GitRepository, "run", refuse)


async def test_asking_again_within_seconds_of_a_capture_answers_with_it(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted from when the capture finished, however long its publication took."""
    root, checkout = await _edited(tmp_path)
    clock = [0.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    monkeypatch.setattr(snapshot_capture.time, "time", lambda: clock[0])
    real_publish = snapshot_capture.publish

    async def slow_publish(*args: Any, **kwargs: Any) -> Any:
        clock[0] += snapshot_capture.REUSE_WITHIN_S
        return await real_publish(*args, **kwargs)

    monkeypatch.setattr(snapshot_capture, "publish", slow_publish)
    gate = _Gate(monkeypatch)
    gate.release()
    captured = (await _collect(await snapshots.request_capture(checkout, root)))[-1]
    assert captured.snapshot is not None

    clock[0] += snapshot_capture.REUSE_WITHIN_S - 1
    with monkeypatch.context() as no_git:
        _refuse_git(no_git)
        again = await _collect(await snapshots.request_capture(checkout, root))
    clock[0] += 1
    later = await _collect(await snapshots.request_capture(checkout, root))

    assert [update.phase for update in again] == [CapturePhase.DONE]
    assert again[0].reused and again[0].snapshot == captured.snapshot
    assert later[-1].phase is CapturePhase.DONE and not later[-1].reused
    assert gate.runs == 2


async def test_asking_again_soon_after_a_checkout_with_no_commit_was_captured_reuses_it(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("new\n")
    checkout = await _discover(root)
    snapshots = WorkingCopySnapshots(stores, clock=lambda: 0.0)
    gate = _Gate(monkeypatch)
    gate.release()
    captured = (await _collect(await snapshots.request_capture(checkout, root)))[-1]
    assert captured.phase is CapturePhase.DONE and captured.snapshot is None

    _refuse_git(monkeypatch)
    again = await _collect(await snapshots.request_capture(checkout, root))

    assert [(each.phase, each.reused, each.snapshot) for each in again] == [
        (CapturePhase.DONE, True, None)
    ]
    assert gate.runs == 1


async def test_after_a_timeout_asking_never_skips_the_wait(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    runs = []

    async def times_out(*_args: object, **_kwargs: object) -> None:
        runs.append(1)
        raise GitError(GitProblem.TIMEOUT)

    monkeypatch.setattr(snapshot_capture, "capture", times_out)
    failed = (await _collect(await snapshots.request_capture(checkout, root)))[-1]
    waiting = await _collect(await snapshots.request_capture(checkout, root))
    clock[0] = failed.retry_at or 0.0
    retried = await _collect(await snapshots.request_capture(checkout, root))

    assert failed.phase is CapturePhase.FAILED and failed.problem is CaptureProblem.TIMED_OUT
    assert failed.retry_at == 1000.0 + snapshot_capture.REFRESH_AFTER_S
    assert [(each.problem, each.retry_at) for each in waiting] == [
        (CaptureProblem.TIMED_OUT, failed.retry_at)
    ]
    assert retried[-1].problem is CaptureProblem.TIMED_OUT and len(runs) == 2


async def test_after_another_failure_asking_skips_the_wait_at_most_every_few_seconds(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    runs = []

    failing = [True]
    real_capture = snapshot_capture.capture

    async def fails(*args: Any, **kwargs: Any) -> Any:
        runs.append(1)
        if failing[0]:
            raise GitError(GitProblem.FAILED)
        return await real_capture(*args, **kwargs)

    monkeypatch.setattr(snapshot_capture, "capture", fails)
    monkeypatch.setattr(snapshot_capture.time, "time", lambda: clock[0])
    answers = []
    for step in (0, 0, 0, snapshot_capture.RETRY_BYPASS_INTERVAL_S):
        clock[0] += step
        answers.append((await _collect(await snapshots.request_capture(checkout, root)))[-1])

    assert [each.problem for each in answers] == [CaptureProblem.GIT_FAILED] * 4
    assert [each.capture_id != "" for each in answers] == [True, True, False, True]
    assert len(runs) == 3

    # The next skip succeeds; asking again at once reuses it, not the earlier failure.
    failing[0] = False
    clock[0] += snapshot_capture.RETRY_BYPASS_INTERVAL_S
    recovered = (await _collect(await snapshots.request_capture(checkout, root)))[-1]
    again = await _collect(await snapshots.request_capture(checkout, root))

    assert recovered.phase is CapturePhase.DONE and not recovered.reused
    assert [(each.phase, each.reused) for each in again] == [(CapturePhase.DONE, True)]
    assert len(runs) == 4


async def test_a_stream_ends_at_its_limit_and_asking_again_joins_the_same_capture(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)
    snapshots.latest(checkout, root)  # the capture starts, so its store is made, first
    await gate.started(1)

    with monkeypatch.context() as short:  # only the first stream ends early
        short.setattr(snapshot_subscriptions, "STREAM_LIMIT_S", 0.3)
        short.setattr(snapshot_subscriptions, "HEARTBEAT_S", 0.05)
        first = await _collect(await snapshots.request_capture(checkout, root))
    again = await snapshots.request_capture(checkout, root)
    gate.release()
    rest = await _collect(again)

    assert len(first) >= 3  # the first message, then heartbeats while nothing changed
    assert all(update.phase is CapturePhase.QUEUED for update in first)
    assert first[-1].still_running and not any(update.still_running for update in first[:-1])
    assert first[0].joined and rest[0].joined and rest[0].capture_id == first[0].capture_id
    assert rest[-1].phase is CapturePhase.DONE and gate.runs == 1


async def test_shutdown_tells_every_caller_the_capture_is_gone(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)
    followers = [_following(await snapshots.request_capture(checkout, root)) for _ in range(2)]
    await gate.started(1)

    await snapshots.cancel_captures()

    for follower in followers:
        last = (await follower)[-1]
        assert (last.phase, last.problem) == (CapturePhase.FAILED, CaptureProblem.UNAVAILABLE)


async def test_shutdown_before_a_capture_takes_its_first_step_still_tells_its_callers(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    handle = await snapshots.request_capture(checkout, root)  # its task hasn't run yet

    await snapshots.cancel_captures()

    assert [(each.phase, each.problem) for each in await _collect(handle)][-1] == (
        CapturePhase.FAILED,
        CaptureProblem.UNAVAILABLE,
    )
    assert snapshots._checkouts[checkout.top_level].subscriptions == []


async def test_a_request_still_reading_head_at_shutdown_starts_no_capture(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    reading, release = asyncio.Event(), asyncio.Event()
    real_head = snapshot_capture._head

    async def held_head(repository: GitRepository) -> str | None:
        reading.set()
        await release.wait()
        return await real_head(repository)

    monkeypatch.setattr(snapshot_capture, "_head", held_head)
    pending = asyncio.ensure_future(snapshots.request_capture(checkout, root))
    await asyncio.wait_for(reading.wait(), 10)

    await snapshots.cancel_captures()
    release.set()
    answer = await _collect(await pending)

    assert [(each.phase, each.problem) for each in answer] == [
        (CapturePhase.FAILED, CaptureProblem.UNAVAILABLE)
    ]
    assert not snapshots.capturing(checkout)
    assert snapshots.latest(checkout, root) is None and not snapshots.capturing(checkout)


async def test_callers_past_the_checkout_or_host_limit_are_told_to_ask_later(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_capture, "MAX_SUBSCRIPTIONS_PER_CHECKOUT", 2)
    monkeypatch.setattr(snapshot_capture, "MAX_SUBSCRIPTIONS_PER_HOST", 3)
    first, other = _repository(tmp_path / "first"), _repository(tmp_path / "other")
    first_checkout, other_checkout = await _discover(first), await _discover(other)
    snapshots = WorkingCopySnapshots(stores)
    _Gate(monkeypatch)  # holds both captures, so every caller stays subscribed

    open_ones = [await snapshots.request_capture(first_checkout, first) for _ in range(2)]
    over_checkout = await snapshots.request_capture(first_checkout, first)
    open_ones.append(await snapshots.request_capture(other_checkout, other))
    over_host = await snapshots.request_capture(other_checkout, other)

    for refused in (over_checkout, over_host):
        answer = await _collect(refused)
        assert [(each.phase, each.problem) for each in answer] == [
            (CapturePhase.FAILED, CaptureProblem.BUSY)
        ]
    open_ones[0].close()  # one leaves: there's room again
    assert (await anext((await snapshots.request_capture(other_checkout, other)).updates())).joined
    await snapshots.cancel_captures()


@pytest.mark.parametrize(
    ("per_checkout", "per_host"), [(16, 64), (16, 10)], ids=["checkout limit", "host limit"]
)
async def test_callers_asking_at_once_never_exceed_the_limits(
    stores: SnapshotStores,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    per_checkout: int,
    per_host: int,
) -> None:
    monkeypatch.setattr(snapshot_capture, "MAX_SUBSCRIPTIONS_PER_CHECKOUT", per_checkout)
    monkeypatch.setattr(snapshot_capture, "MAX_SUBSCRIPTIONS_PER_HOST", per_host)
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    _Gate(monkeypatch)  # holds the capture, so every caller let in stays subscribed

    handles = await asyncio.gather(*(snapshots.request_capture(checkout, root) for _ in range(40)))

    limit = min(per_checkout, per_host)
    assert len(snapshots._checkouts[checkout.top_level].subscriptions) == limit
    refused = [handle for handle in handles if handle._subscription is None]
    assert len(refused) == 40 - limit
    for handle in refused:
        assert [(each.phase, each.problem) for each in await _collect(handle)] == [
            (CapturePhase.FAILED, CaptureProblem.BUSY)
        ]
    await snapshots.cancel_captures()


async def test_a_checkout_still_changing_ends_the_stream_and_answers_with_its_last_snapshot(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. an agent committing in a loop: the stream ends, and asking can't restart it."""
    root, checkout = await _edited(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(snapshot_capture.time, "time", lambda: clock[0])
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    published = (await _collect(await snapshots.request_capture(checkout, root)))[-1].snapshot
    assert published is not None and published.commit is not None
    (root / "a.txt").write_text("edited again\n")
    clock[0] += snapshot_capture.REUSE_WITHIN_S
    runs = []

    async def head_moves(*_args: object, **_kwargs: object) -> None:
        runs.append(1)
        raise HeadMoved

    monkeypatch.setattr(snapshot_capture, "capture", head_moves)
    updates = await _collect(await snapshots.request_capture(checkout, root))
    ran = len(runs)

    assert ran == 1 + snapshot_capture.MAX_RERUNS
    assert (updates[-1].phase, updates[-1].reused) == (CapturePhase.DONE, True)
    assert updates[-1].snapshot == published  # the last one published, not a new one
    assert len({update.capture_id for update in updates}) == ran
    answers = []
    for step in (0, snapshot_capture.RETRY_BYPASS_INTERVAL_S, snapshot_capture.REFRESH_AFTER_S):
        clock[0] += step
        answers.append(await _collect(await snapshots.request_capture(checkout, root)))

    assert [
        [(each.phase, each.reused, each.snapshot) for each in answer] for answer in answers[:2]
    ] == [[(CapturePhase.DONE, True, published)]] * 2
    assert len(runs) == 2 * ran  # once the wait ended, asking captured again


async def test_a_workspace_a_sandbox_could_reach_the_store_from_never_joins(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkout = await _edited(tmp_path)
    sandboxed = root / "sandboxed"
    monkeypatch.setattr(
        snapshot_capture,
        "reachable_by_sandboxes",
        lambda _store, workspace: workspace == sandboxed,
    )
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)
    running = await snapshots.request_capture(checkout, root)

    refused = await _collect(await snapshots.request_capture(checkout, sandboxed))

    assert [(each.phase, each.problem) for each in refused] == [
        (CapturePhase.FAILED, CaptureProblem.UNAVAILABLE)
    ]
    assert len(snapshots._checkouts[checkout.top_level].subscriptions) == 1
    gate.release()
    finished = (await _collect(running))[-1]
    assert finished.phase is CapturePhase.DONE and finished.snapshot is not None

    # The capture that just finished would be reused, but not for this workspace either.
    reused = await _collect(await snapshots.request_capture(checkout, root))
    refused_again = await _collect(await snapshots.request_capture(checkout, sandboxed))

    assert [(each.phase, each.reused) for each in reused] == [(CapturePhase.DONE, True)]
    assert [(each.phase, each.problem, each.snapshot) for each in refused_again] == [
        (CapturePhase.FAILED, CaptureProblem.UNAVAILABLE, None)
    ]


async def test_a_request_still_in_the_sandbox_check_at_shutdown_reuses_nothing(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture finished seconds ago, but shutdown removes its store meanwhile."""
    root, checkout = await _edited(tmp_path)
    snapshots = WorkingCopySnapshots(stores)
    assert (await _collect(await snapshots.request_capture(checkout, root)))[-1].snapshot
    checking, release = threading.Event(), threading.Event()

    def held_check(_store: Path, _workspace: Path) -> bool:
        checking.set()
        assert release.wait(10)
        return False

    monkeypatch.setattr(snapshot_capture, "reachable_by_sandboxes", held_check)
    try:
        pending = asyncio.ensure_future(snapshots.request_capture(checkout, root))
        assert await asyncio.to_thread(checking.wait, 10)

        await snapshots.cancel_captures()
        release.set()
        answer = await _collect(await pending)
    finally:
        release.set()  # never leave the check's thread waiting

    assert [(each.phase, each.problem, each.snapshot) for each in answer] == [
        (CapturePhase.FAILED, CaptureProblem.UNAVAILABLE, None)
    ]


async def test_a_checkout_with_no_store_free_is_told_to_ask_later(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_store, "MAX_STORES", 1)
    first, second = _repository(tmp_path / "first"), _repository(tmp_path / "second")
    first_checkout, second_checkout = await _discover(first), await _discover(second)
    snapshots = WorkingCopySnapshots(stores)
    gate = _Gate(monkeypatch)
    running = await snapshots.request_capture(first_checkout, first)
    await gate.started(1)

    refused = await _collect(await snapshots.request_capture(second_checkout, second))

    assert (refused[-1].phase, refused[-1].problem) == (CapturePhase.FAILED, CaptureProblem.BUSY)
    gate.release()
    assert (await _collect(running))[-1].phase is CapturePhase.DONE
