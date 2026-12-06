"""Worker growth may be unavailable while existing workers can still run jobs."""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import pytest

from omnigent.util.thread_pool import ResourceTolerantThreadPoolExecutor
from tests.budgets import budget


def test_busy_pool_retains_jobs_when_another_worker_cannot_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    release = threading.Event()
    started = threading.Event()
    calls: list[int] = []
    pool = ResourceTolerantThreadPoolExecutor(max_workers=2)

    def hold() -> None:
        started.set()
        assert release.wait(budget(10))

    def record(value: int) -> int:
        calls.append(value)
        return value

    first = pool.submit(hold)
    assert started.wait(budget(2))
    try:
        with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):

            class RejectedThread(threading.Thread):
                def start(self) -> None:
                    raise RuntimeError("can't start new thread")

            patch.setattr(
                "concurrent.futures.thread.threading",
                SimpleNamespace(**(vars(threading) | {"Thread": RejectedThread})),
            )
            second = pool.submit(record, 2)
            third = pool.submit(record, 3)
            assert not second.done() and not third.done()
        release.set()
        first.result(timeout=budget(2))
        assert second.result(timeout=budget(2)) == 2
        assert third.result(timeout=budget(2)) == 3
        assert calls == [2, 3]
        assert len([r for r in caplog.records if "worker" in r.message]) == 1
        assert pool.submit(record, 4).result(timeout=budget(2)) == 4
    finally:
        release.set()
        pool.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("has_worker", [False, True])
def test_pool_does_not_mask_unrecoverable_start_errors(
    monkeypatch: pytest.MonkeyPatch, has_worker: bool
) -> None:
    release = threading.Event()
    started = threading.Event()
    pool = ResourceTolerantThreadPoolExecutor(max_workers=2)

    def hold() -> None:
        started.set()
        assert release.wait(budget(10))

    if has_worker:
        pool.submit(hold)
        assert started.wait(budget(2))
    message = "threads can only be started once" if has_worker else "can't start new thread"

    class RejectedThread(threading.Thread):
        def start(self) -> None:
            raise RuntimeError(message)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                "concurrent.futures.thread.threading",
                SimpleNamespace(**(vars(threading) | {"Thread": RejectedThread})),
            )
            with pytest.raises(RuntimeError, match=message):
                pool.submit(lambda: None)
    finally:
        release.set()
        pool.shutdown(wait=True, cancel_futures=True)
