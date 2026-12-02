"""Leased, paced background workers over the beta tables: the expiry purge and the
deleted-project sweep.

Retention runs while the deployment-wide Factory gate is enabled, including for
individually disabled projects. A run takes its lease in the default workspace
(``DEFAULT_WORKSPACE_ID``, 0) whatever the caller's scope, so every pod contends for
the same lease. It then works in bounded batches,
pausing after each full one and renewing the lease, and stops when its time budget
is spent, a batch runs slow, or the lease is lost.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.cleanup import delete_project_batch
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

_logger = logging.getLogger(__name__)

#: Seconds a run's lease lasts between renewals.
LEASE_SECONDS = 120


@dataclass(frozen=True)
class Pacing:
    """How long a run works and how it paces itself.

    :param budget_seconds: Most time one run works.
    :param pause_seconds: Pause after each full batch.
    :param slow_batch_seconds: A batch slower than this ends the run, since the
        database is likely under load.
    """

    budget_seconds: float = 30.0
    pause_seconds: float = 0.2
    slow_batch_seconds: float = 5.0


DEFAULT_PACING = Pacing()


class _Run:
    """One leased run's budget, pacing and lease renewal."""

    def __init__(
        self,
        store: SqlAlchemyBetaFactoryStore,
        lease: str,
        holder: str,
        pacing: Pacing,
        monotonic: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self._store, self._lease, self._holder = store, lease, holder
        self._pacing, self._monotonic, self._sleep = pacing, monotonic, sleep
        self._deadline = monotonic() + pacing.budget_seconds
        self.stopped = False
        self.deleted = 0

    def renew(self, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Take or renew the lease, saving *state* when given; ``None`` when held elsewhere."""
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            saved = self._store.acquire_lease(
                self._lease, self._holder, LEASE_SECONDS, state=state
            )
        self.stopped = self.stopped or saved is None
        return saved

    def finish(self, *, completed: bool = False) -> None:
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            self._store.release_lease(self._lease, self._holder, completed=completed)

    def out_of_time(self) -> bool:
        self.stopped = self.stopped or self._monotonic() >= self._deadline
        return self.stopped

    def batch(self, work: Callable[[], int], *, state: dict[str, Any] | None = None) -> int:
        """Run one batch unless the run has stopped; returns its row count, 0 once stopped."""
        if self.out_of_time():
            return 0
        started = self._monotonic()
        count = work()
        self.deleted += count
        if self._monotonic() - started > self._pacing.slow_batch_seconds:
            _logger.info("Ending a beta %s run early after a slow batch", self._lease)
            self.stopped = True
        if (
            self.renew(state) is not None
            and not self.stopped
            and (
                count >= beta_store.DELETE_BATCH
                or (
                    state is not None
                    and state.get("step") == 0
                    and not state.get("documents_complete")
                )
                or (
                    state is not None
                    and state.get("projects_complete")
                    and not state.get("queue_complete")
                )
            )
        ):
            self._sleep(self._pacing.pause_seconds)
        return count


def run_purge(
    store: SqlAlchemyBetaFactoryStore,
    *,
    holder: str,
    pacing: Pacing = DEFAULT_PACING,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """One leased purge run across every workspace; returns how many rows it deleted.

    The run takes its lease in ``DEFAULT_WORKSPACE_ID`` (0) whatever the caller's
    scope, so purges on every pod contend for that one lease.

    :param holder: This worker's identity, unique per process, e.g. ``"host:pid"``.
    """
    run = _Run(store, "purge", holder, pacing, monotonic, sleep)
    state = run.renew()
    if state is None:
        return 0
    steps = store.purge_steps(state)
    index = state.get("step", 0)
    if type(index) is not int or not 0 <= index < len(steps):
        index = 0
    state["step"] = index
    try:
        while index < len(steps) and not run.stopped:
            count = run.batch(steps[index], state=state)
            if run.stopped:
                break
            more = (
                not state.get("documents_complete")
                if index == 0
                else count >= beta_store.DELETE_BATCH
            )
            if not more:
                index += 1
                state["step"] = index
                run.renew(state)
    finally:
        run.finish(completed=index == len(steps) and not run.stopped)
    return run.deleted


def run_sweep(
    store: SqlAlchemyBetaFactoryStore,
    *,
    holder: str,
    pacing: Pacing = DEFAULT_PACING,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """One leased pass deleting the beta rows of projects that no longer exist.

    Each page of projects is checked against ``projects``, and each missing project's
    rows go as a project delete removes them, cleaners first. The cursor is saved in the
    lease once a page's projects are cleared, so the next run resumes there; a
    finished walk starts over. A separate primary-key walk removes orphaned queue
    rows, including projects with no documents or events. Returns rows deleted.

    :param holder: This worker's identity, unique per process, e.g. ``"host:pid"``.
    """
    run = _Run(store, "sweep", holder, pacing, monotonic, sleep)
    state = run.renew()
    if state is None:
        return 0
    completed = False
    try:
        cursor = state.get("cursor")
        while not state.get("projects_complete") and not run.out_of_time():
            missing, cursor = store.deleted_projects(cursor)
            for workspace, project in missing:
                with workspace_scope(workspace):
                    while run.batch(partial(delete_project_batch, store, project)):
                        pass
            if run.stopped:
                break
            state["cursor"] = cursor
            if cursor is None:
                state["projects_complete"] = True
            if run.renew(state) is None:
                break
        while state.get("projects_complete") and not run.out_of_time():
            run.batch(partial(store.sweep_queue, state), state=state)
            if state.get("queue_complete"):
                completed = True
                break
    finally:
        run.finish(completed=completed)
    return run.deleted
