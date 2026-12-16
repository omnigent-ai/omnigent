"""Regression tests for the asynchronous pending-elicitation count mirror."""

from __future__ import annotations

import threading
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast
from unittest.mock import patch

from cachetools import LRUCache

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.stores import ConversationStore


class RecordingStore:
    """In-memory stand-in for the external conversation store."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.attempts: list[int] = []
        self.fail_zero_once = False
        self.fail_zero_always = False
        self.failure_started: threading.Event | None = None
        self.allow_failure: threading.Event | None = None

    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        self.attempts.append(count)
        if count == 0 and (self.fail_zero_once or self.fail_zero_always):
            self.fail_zero_once = False
            if self.failure_started is not None:
                self.failure_started.set()
            if self.allow_failure is not None and not self.allow_failure.wait(10):
                raise AssertionError("test did not release the failed write")
            raise OSError("transient store failure")
        self.counts[conversation_id] = count

    def list_child_conversation_ids_page(
        self, conversation_id: str, *, limit: int
    ) -> list[tuple[str, Any]]:
        return []

    def get_session_activity(self, conversation_ids: list[str]) -> dict[str, Any]:
        return {}


class ScopedRecordingStore(RecordingStore):
    """Simulate workspace-scoped persistence for colliding conversation ids."""

    def __init__(self) -> None:
        super().__init__()
        self.scoped_counts: dict[tuple[int, str], int] = {}

    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        super().set_pending_elicitation_count(conversation_id, count)
        self.scoped_counts[current_workspace_id(), conversation_id] = count


class ManualRetryScheduler:
    """Control backoff without depending on wall-clock timing."""

    def __init__(self) -> None:
        self.callbacks: list[Callable[[], None]] = []
        self.delays: list[float] = []

    def schedule(self, delay: float, callback: Callable[[], None]) -> None:
        self.delays.append(delay)
        self.callbacks.append(callback)

    def run_next(self) -> None:
        self.callbacks.pop(0)()


def flush_writes() -> None:
    executor = session_live_state._executor
    if executor is None:
        session_live_state.submit("test barrier", lambda: None).result(timeout=10)
    else:
        executor.submit(lambda: None).result(timeout=10)


def request(conversation_id: str = "conversation") -> None:
    pending_elicitations.record_publish(
        conversation_id,
        {"type": "response.elicitation_request", "elicitation_id": "question"},
    )


class PendingCountTest(unittest.TestCase):
    def setUp(self) -> None:
        pending_elicitations.reset_for_tests()
        self.store = RecordingStore()
        session_live_state.configure(cast(ConversationStore, self.store))
        pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)

    def tearDown(self) -> None:
        pending_elicitations.set_count_persist_hook(None)
        flush_writes()
        session_live_state.configure(None)
        pending_elicitations.reset_for_tests()

    def test_late_publish_notification_cannot_restore_answered_count(self) -> None:
        parked = threading.Event()
        release = threading.Event()
        notify = pending_elicitations._notify_count_hook

        def pause_publish(*args: Any) -> None:
            if args[1] == 1:
                parked.set()
                if not release.wait(10):
                    raise AssertionError("test did not release the publish")
            notify(*args)

        with patch.object(pending_elicitations, "_notify_count_hook", side_effect=pause_publish):
            with ThreadPoolExecutor(max_workers=2) as threads:
                publish = threads.submit(request)
                try:
                    self.assertTrue(parked.wait(10), "publish did not reach its notification")
                    resolve = threads.submit(
                        pending_elicitations.resolve, "conversation", "question"
                    )
                    resolve.result(timeout=10)
                    flush_writes()
                    self.assertEqual(self.store.counts["conversation"], 0)
                    self.assertEqual(len(session_live_state._pending_count_writes), 0)
                    self.assertEqual(len(pending_elicitations._count_notifications), 1)
                    session_live_state.persist_pending_count("conversation", 1)
                    flush_writes()
                    self.assertEqual(self.store.counts["conversation"], 0)
                finally:
                    release.set()
                publish.result(timeout=10)
        flush_writes()
        self.assertEqual(pending_elicitations.count_for("conversation"), 0)
        self.assertEqual(self.store.counts["conversation"], 0)
        self.assertEqual(len(pending_elicitations._count_notifications), 0)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def test_notification_overtaken_inside_hook_is_not_enqueued(self) -> None:
        parked = threading.Event()
        release = threading.Event()

        def pause_inside_hook(conversation_id: str, count: int) -> None:
            if count == 1:
                parked.set()
                if not release.wait(10):
                    raise AssertionError("test did not release the publish")
            session_live_state.persist_pending_count(conversation_id, count)

        pending_elicitations.set_count_persist_hook(pause_inside_hook)
        with ThreadPoolExecutor(max_workers=2) as threads:
            publish = threads.submit(request)
            try:
                self.assertTrue(parked.wait(10), "publish did not enter its callback")
                resolve = threads.submit(pending_elicitations.resolve, "conversation", "question")
                resolve.result(timeout=10)
                flush_writes()
                self.assertEqual(self.store.counts["conversation"], 0)
            finally:
                release.set()
            publish.result(timeout=10)
        flush_writes()
        self.assertEqual(self.store.counts["conversation"], 0)
        self.assertEqual(self.store.attempts, [0])
        self.assertEqual(len(pending_elicitations._count_notifications), 0)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def _check_delayed_first_enqueue(self, *, resolved: bool) -> None:
        parked = threading.Event()
        release = threading.Event()
        submit = session_live_state.submit

        def pause_first(description: str, *args: Any, **kwargs: Any) -> Any:
            if description == "pending_count" and args[2] == 1 and not parked.is_set():
                parked.set()
                if not release.wait(10):
                    raise AssertionError("test did not release the enqueue")
            return submit(description, *args, **kwargs)

        with patch.object(session_live_state, "submit", side_effect=pause_first):
            with ThreadPoolExecutor(max_workers=2) as threads:
                publish = threads.submit(request)
                try:
                    self.assertTrue(parked.wait(10), "publish did not reach submission")
                    if resolved:
                        pending_elicitations.resolve("conversation", "question")
                    else:
                        request()
                    flush_writes()
                finally:
                    release.set()
                publish.result(timeout=10)
        flush_writes()
        expected = 0 if resolved else 1
        self.assertEqual(self.store.attempts, [expected])
        self.assertEqual(self.store.counts["conversation"], expected)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def test_delayed_first_enqueue_cannot_restore_an_answered_count(self) -> None:
        self._check_delayed_first_enqueue(resolved=True)

    def test_duplicate_count_reuses_delayed_first_enqueue(self) -> None:
        self._check_delayed_first_enqueue(resolved=False)

    def test_failing_count_callback_releases_notification_fence(self) -> None:
        def fail_hook(conversation_id: str, count: int) -> None:
            raise ValueError("callback failed")

        pending_elicitations.set_count_persist_hook(fail_hook)
        with self.assertRaisesRegex(ValueError, "callback failed"):
            request()
        self.assertEqual(len(pending_elicitations._count_notifications), 0)
        self.assertEqual(pending_elicitations.count_notification_revision(), 0)

    def test_dedupe_eviction_cannot_hide_a_later_count(self) -> None:
        cache: WorkspaceScopedCache[str, int] = WorkspaceScopedCache(lambda: LRUCache(maxsize=1))
        with patch.object(session_live_state, "_last_pending", cache):
            session_live_state.persist_pending_count("conversation", 1)
            flush_writes()
            session_live_state.persist_pending_count("other", 1)
            flush_writes()
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
            session_live_state.persist_pending_count("other", 1)
            flush_writes()
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
        self.assertEqual(self.store.counts, {"conversation": 0, "other": 1})
        self.assertEqual(self.store.attempts, [1, 1, 0, 1, 0])
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def test_already_queued_count_transitions_are_written_in_order(self) -> None:
        worker_parked = threading.Event()
        release_worker = threading.Event()

        def hold_worker() -> None:
            worker_parked.set()
            if not release_worker.wait(10):
                raise AssertionError("test did not release the worker")

        session_live_state.submit("test blocker", hold_worker)
        try:
            self.assertTrue(worker_parked.wait(10), "the worker did not reach the blocker")
            request()
            pending_elicitations.record_publish(
                "conversation",
                {"type": "response.elicitation_request", "elicitation_id": "question-2"},
            )
            pending_elicitations.resolve("conversation", "question")
            pending_elicitations.resolve("conversation", "question-2")
        finally:
            release_worker.set()
        flush_writes()
        self.assertEqual(self.store.attempts, [1, 2, 1, 0])
        self.assertEqual(self.store.counts["conversation"], 0)

    def test_reconcile_repairs_a_stale_count(self) -> None:
        request()
        flush_writes()
        pending_elicitations.set_count_persist_hook(None)
        pending_elicitations.resolve("conversation", "question")
        pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)
        repair = session_live_state.reconcile_pending_count("conversation", 1)
        self.assertIsNotNone(repair)
        self.assertTrue(repair.result(timeout=10))
        flush_writes()
        self.assertEqual(self.store.counts["conversation"], 0)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)
        self.assertEqual(len(pending_elicitations._count_notifications), 0)

    def test_reconcile_cannot_hide_a_newer_repark(self) -> None:
        repair_started = threading.Event()
        release_repair = threading.Event()
        resolve_paused = threading.Event()
        release_resolve = threading.Event()

        class BlockingRepairStore(RecordingStore):
            def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
                if count == 0:
                    repair_started.set()
                    if not release_repair.wait(10):
                        raise AssertionError("test did not release the repair")
                super().set_pending_elicitation_count(conversation_id, count)

        store = BlockingRepairStore()
        session_live_state.configure(cast(ConversationStore, store))
        request()
        flush_writes()
        notify = pending_elicitations._notify_count_hook

        def pause_resolve(*args: Any) -> None:
            if args[1] == 0:
                resolve_paused.set()
                if not release_resolve.wait(10):
                    raise AssertionError("test did not release the resolve callback")
            notify(*args)

        with patch.object(pending_elicitations, "_notify_count_hook", side_effect=pause_resolve):
            with ThreadPoolExecutor(max_workers=1) as threads:
                resolve = threads.submit(pending_elicitations.resolve, "conversation", "question")
                try:
                    self.assertTrue(resolve_paused.wait(10), "resolve did not reach its callback")
                    repair = session_live_state.reconcile_pending_count("conversation", 1)
                    self.assertIsNotNone(repair)
                    self.assertTrue(repair_started.wait(10), "repair did not reach the store")
                    request()
                finally:
                    release_repair.set()
                    release_resolve.set()
                resolve.result(timeout=10)
                self.assertTrue(repair.result(timeout=10))
        flush_writes()
        self.assertEqual(pending_elicitations.count_for("conversation"), 1)
        self.assertEqual(store.counts["conversation"], 1)
        self.assertEqual(store.attempts, [1, 0, 1])
        self.assertEqual(len(session_live_state._pending_count_writes), 0)
        self.assertEqual(len(pending_elicitations._count_notifications), 0)

    def test_retry_cannot_overwrite_reconciled_newer_count(self) -> None:
        scheduler = ManualRetryScheduler()
        resolve_paused = threading.Event()
        release_resolve = threading.Event()

        class FailingRequestStore(RecordingStore):
            fail_one_once = True

            def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
                if count == 1 and self.fail_one_once:
                    self.fail_one_once = False
                    self.attempts.append(count)
                    raise OSError("transient store failure")
                super().set_pending_elicitation_count(conversation_id, count)

        store = FailingRequestStore()
        session_live_state.configure(cast(ConversationStore, store))
        notify = pending_elicitations._notify_count_hook

        def pause_resolve(*args: Any) -> None:
            if args[1] == 0:
                resolve_paused.set()
                if not release_resolve.wait(10):
                    raise AssertionError("test did not release the resolve callback")
            notify(*args)

        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
            request()
            flush_writes()
            self.assertEqual(len(scheduler.callbacks), 1)
            with patch.object(
                pending_elicitations, "_notify_count_hook", side_effect=pause_resolve
            ):
                with ThreadPoolExecutor(max_workers=1) as threads:
                    resolve = threads.submit(
                        pending_elicitations.resolve, "conversation", "question"
                    )
                    try:
                        self.assertTrue(
                            resolve_paused.wait(10), "resolve did not reach its callback"
                        )
                        repair = session_live_state.reconcile_pending_count("conversation", 1)
                        self.assertIsNotNone(repair)
                        self.assertTrue(repair.result(timeout=10))
                        scheduler.run_next()
                        flush_writes()
                        self.assertEqual(store.counts["conversation"], 0)
                    finally:
                        release_resolve.set()
                    resolve.result(timeout=10)
            flush_writes()
        self.assertEqual(store.attempts, [0, 1, 0, 0])
        self.assertEqual(store.counts["conversation"], 0)

    def test_failed_resolution_is_retried_without_another_event(self) -> None:
        scheduler = ManualRetryScheduler()
        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            request()
            flush_writes()
            self.store.fail_zero_once = True
            pending_elicitations.resolve("conversation", "question")
            flush_writes()
            self.assertEqual(self.store.attempts, [1, 0])
            self.assertEqual(len(session_live_state._pending_count_writes), 1)
            scheduler.run_next()
            flush_writes()
        self.assertEqual(self.store.attempts, [1, 0, 0])
        self.assertEqual(self.store.counts["conversation"], 0)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def test_retry_survives_a_logging_failure(self) -> None:
        scheduler = ManualRetryScheduler()
        self.store.fail_zero_once = True
        with (
            patch.object(session_live_state, "_schedule_retry", scheduler.schedule),
            patch.object(session_live_state._logger, "warning", side_effect=OSError("log failed")),
        ):
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
            self.assertEqual(len(scheduler.callbacks), 1)
            scheduler.run_next()
            flush_writes()
        self.assertEqual(self.store.attempts, [0, 0])
        self.assertEqual(self.store.counts["conversation"], 0)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def test_retry_scheduling_failure_evicts_dedupe_even_if_logging_fails(self) -> None:
        self.store.fail_zero_once = True
        with (
            patch.object(
                session_live_state, "_schedule_retry", side_effect=RuntimeError("timer failed")
            ),
            patch.object(session_live_state._logger, "warning", side_effect=OSError("log failed")),
        ):
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
        self.assertEqual(len(session_live_state._pending_count_writes), 0)
        session_live_state.persist_pending_count("conversation", 0)
        flush_writes()
        self.assertEqual(self.store.attempts, [0, 0])
        self.assertEqual(self.store.counts["conversation"], 0)

    def test_real_timer_requeues_a_failed_write(self) -> None:
        delivered = threading.Event()

        class SignallingStore(RecordingStore):
            def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
                super().set_pending_elicitation_count(conversation_id, count)
                if count == 0:
                    delivered.set()

        store = SignallingStore()
        store.fail_zero_once = True
        session_live_state.configure(cast(ConversationStore, store))
        session_live_state.persist_pending_count("conversation", 0)
        self.assertTrue(delivered.wait(10), "the retry did not reach the store")
        flush_writes()
        self.assertEqual(store.attempts, [0, 0])
        self.assertEqual(store.counts["conversation"], 0)

    def test_newer_count_cancels_failed_write_retry(self) -> None:
        scheduler = ManualRetryScheduler()
        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            self.store.fail_zero_once = True
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
            self.assertEqual(len(scheduler.callbacks), 1)
            request()
            flush_writes()
            scheduler.run_next()
            flush_writes()
        self.assertEqual(self.store.attempts, [0, 1])
        self.assertEqual(self.store.counts["conversation"], 1)
        self.assertEqual(len(session_live_state._pending_count_writes), 0)

    def test_newer_count_cancels_a_failure_already_in_progress(self) -> None:
        scheduler = ManualRetryScheduler()
        self.store.fail_zero_once = True
        self.store.failure_started = threading.Event()
        self.store.allow_failure = threading.Event()
        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            session_live_state.persist_pending_count("conversation", 0)
            try:
                self.assertTrue(
                    self.store.failure_started.wait(10), "the first write did not start"
                )
                request()
            finally:
                self.store.allow_failure.set()
            flush_writes()
        self.assertEqual(self.store.attempts, [0, 1])
        self.assertEqual(self.store.counts["conversation"], 1)
        self.assertEqual(scheduler.callbacks, [])

    def test_retry_preserves_workspace_when_ids_collide(self) -> None:
        scheduler = ManualRetryScheduler()
        store = ScopedRecordingStore()
        session_live_state.configure(cast(ConversationStore, store))
        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            with workspace_scope(1):
                request()
                flush_writes()
                store.fail_zero_once = True
                pending_elicitations.resolve("conversation", "question")
                flush_writes()
            with workspace_scope(2):
                request()
                flush_writes()
                scheduler.run_next()
                flush_writes()
        self.assertEqual(store.scoped_counts, {(1, "conversation"): 0, (2, "conversation"): 1})

    def test_pending_retry_does_not_block_unrelated_writes(self) -> None:
        scheduler = ManualRetryScheduler()
        unrelated: list[str] = []
        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            request()
            flush_writes()
            self.store.fail_zero_once = True
            pending_elicitations.resolve("conversation", "question")
            flush_writes()
            session_live_state.submit("unrelated", unrelated.append, "written")
            flush_writes()
            self.assertEqual(unrelated, ["written"])
            self.assertEqual(self.store.counts["conversation"], 1)
            self.assertEqual(len(scheduler.callbacks), 1)
            scheduler.run_next()
            flush_writes()
        self.assertEqual(self.store.counts["conversation"], 0)

    def test_exhausted_retry_allows_later_identical_write(self) -> None:
        scheduler = ManualRetryScheduler()
        with patch.object(session_live_state, "_schedule_retry", scheduler.schedule):
            self.store.fail_zero_always = True
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
            while scheduler.callbacks:
                scheduler.run_next()
                flush_writes()
            self.assertEqual(self.store.attempts, [0, 0, 0, 0])
            self.assertEqual(
                scheduler.delays, list(session_live_state._PENDING_COUNT_RETRY_DELAYS)
            )
            self.assertEqual(len(session_live_state._pending_count_writes), 0)
            self.store.fail_zero_always = False
            session_live_state.persist_pending_count("conversation", 0)
            flush_writes()
        self.assertEqual(self.store.counts["conversation"], 0)
        self.assertEqual(self.store.attempts, [0, 0, 0, 0, 0])


if __name__ == "__main__":
    unittest.main()
