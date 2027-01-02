"""Leased, paced background workers over the beta tables: the expiry purge and the
deleted-project sweep, which also checks workspace-wide claims against their holders.

The retention loop gates each tick. Purge and claims use global leases in workspace
0. Project cleanup shares the claims lease unless each pod walks its own slice.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.errors import OmnigentError
from omnigent.factory.background import (
    BackgroundScopeUnavailableError,
    ProjectFilter,
    background_scope,
)
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.cleanup import delete_project_batch
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from omnigent.factory.runtime import BETA_RETENTION_INTERVAL_SECONDS
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

#: Seconds a run's lease lasts between renewals.
LEASE_SECONDS = 120

#: Limit replicated discovery to 400 keys per pod per ten-minute tick.
PROJECT_PAGES_PER_PASS = 4

#: A document key in hex, as the claim walk saves it.
_HEX = re.compile("(?:[0-9a-f]{2})+")

#: Enters the workspace and its configured background principal for claim payload reads.
claim_scope: Callable[[int], AbstractContextManager[Any]] = background_scope


@dataclass(frozen=True)
class Pacing:
    """How long a run works and how it paces itself.

    :param budget_seconds: Most time one run works.
    :param pause_seconds: Pause after each full batch or discovery page.
    :param slow_batch_seconds: A batch or discovery page slower than this ends the run, since the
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
        self._state: dict[str, Any] = {}

    def renew(self, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Take or renew the lease, saving *state* when given; ``None`` when held elsewhere."""
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            saved = self._store.acquire_lease(
                self._lease, self._holder, LEASE_SECONDS, state=state
            )
        self.stopped = self.stopped or saved is None
        if saved is not None:
            self._state = saved
        return saved

    def finish(self, *, completed: bool = False) -> None:
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            self._store.release_lease(self._lease, self._holder, completed=completed)

    def out_of_time(self) -> bool:
        self.stopped = self.stopped or self._monotonic() >= self._deadline
        return self.stopped

    def pause(self) -> None:
        """Wait the pacing interval before more work."""
        self._sleep(self._pacing.pause_seconds)

    def slow(self, started: float) -> bool:
        """Stop the run if a batch or discovery page took too long."""
        if self._monotonic() - started > self._pacing.slow_batch_seconds:
            _logger.info("Ending a beta %s run early after a slow batch or page", self._lease)
            self.stopped = True
        return self.stopped

    def batch(
        self,
        work: Callable[[], int | beta_store.PurgeBatch],
        *,
        state: dict[str, Any] | None = None,
        cursor_key: str = "cursor",
        leased: bool = True,
    ) -> int:
        """Run one batch unless the run has stopped; returns its row count, 0 once stopped."""
        if self.out_of_time():
            return 0
        started = self._monotonic()
        try:
            result = work()
        except beta_store.BetaUnreadableCounterError:
            self.slow(started)
            self.out_of_time()
            raise
        count = result.scanned if isinstance(result, beta_store.PurgeBatch) else result
        self.deleted += result.deleted if isinstance(result, beta_store.PurgeBatch) else result
        stopped = self.slow(started)
        if isinstance(result, beta_store.PurgeBatch):
            # Save committed page progress even when this batch ends the run.
            self.renew(state if state is not None else self._state | {cursor_key: result.cursor})
        elif leased and not stopped:
            self.renew()
        if not self.stopped and count >= beta_store.DELETE_BATCH:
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
    try:
        steps = store.purge_steps(state.get("cursor"))
        retired_after = state.get("retired_queue_after")

        def retire_queue_rows() -> beta_store.PurgeBatch:
            nonlocal retired_after
            result = store.retire_queue_rows(retired_after)
            retired_after = result.cursor
            return result

        steps.append(retire_queue_rows)
        while steps and not run.stopped:
            pending = []
            for step in steps:
                try:
                    count = run.batch(
                        step,
                        cursor_key="retired_queue_after"
                        if step is retire_queue_rows
                        else "cursor",
                    )
                except beta_store.BetaUnreadableCounterError:
                    # The document step excludes this owner before the next batch.
                    if run.stopped:
                        break
                    pending.append(step)
                    continue
                if count >= beta_store.DELETE_BATCH:
                    pending.append(step)
                if run.stopped:
                    break
            steps = pending
    finally:
        # A run that stops early keeps its lease's cursor, so the next run resumes there.
        run.finish(completed=not run.stopped)
    return run.deleted


def _delete_project_in_scope(
    store: SqlAlchemyBetaFactoryStore,
    workspace: int,
    project: str,
    before_delete: Callable[[str], None] | None = None,
) -> int:
    with background_scope(workspace):
        if before_delete is not None:
            before_delete(project)
        return delete_project_batch(store, project)


def run_sweep(
    store: SqlAlchemyBetaFactoryStore,
    *,
    holder: str,
    filter_projects: ProjectFilter | None = None,
    before_delete: Callable[[str], None] | None = None,
    pacing: Pacing = DEFAULT_PACING,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Delete the beta rows of projects that no longer exist.

    Save completed pages locally with an ownership hook or in the global sweep
    lease without one. A walk of the workspace-wide claims then renews each
    held claim and releases those whose holder is gone, one workspace at a time.
    Returns rows deleted.

    :param holder: This worker's identity, unique per process, e.g. ``"host:pid"``.
    """
    if filter_projects is not None:
        # A later tick on this same pod must not renew the completed cycle early.
        holder = f"{holder}:{uuid.uuid4().hex}"
    run = _Run(store, "sweep", holder, pacing, monotonic, sleep)
    leased = filter_projects is None
    state: dict[str, Any] | None = (
        run.renew() if leased else {"cursor": store.project_sweep_cursor}
    )
    if state is None:
        return 0
    completed = False
    unavailable_workspaces: set[int] = set()
    try:
        cursor = state.get("cursor")
        if cursor is not None:
            valid = (
                isinstance(cursor, list)
                and len(cursor) in (1, 3)
                and type(cursor[0]) is int
                and cursor[0] in (0, 1)
            )
            if valid and len(cursor) == 3:
                valid = (
                    type(cursor[1]) is int
                    and -(2**63) <= cursor[1] < 2**63
                    and isinstance(cursor[2], str)
                )
                if valid:
                    try:
                        uuid_to_bytes(cursor[2])
                    except InvalidUuidError:
                        valid = False
            if not valid:
                _logger.warning("Restarting beta lease sweep: cursor has an invalid shape")
                cursor = None
        pages = 0
        while state.get("projects_complete") is not True and not run.out_of_time():
            started = monotonic()
            missing, cursor = store.deleted_projects(cursor, filter_projects=filter_projects)
            if run.slow(started):
                break
            for workspace, project in missing:
                if workspace in unavailable_workspaces:
                    continue
                try:
                    prepare = before_delete
                    while run.batch(
                        partial(_delete_project_in_scope, store, workspace, project, prepare),
                        leased=leased,
                    ):
                        # Prepare only the first batch; later batches have the same managers.
                        prepare = None
                except OmnigentError as error:
                    _logger.warning(
                        "Skipping beta cleanup for project %s in workspace %d (%s)",
                        project,
                        workspace,
                        error.code,
                    )
                except SQLAlchemyError as error:
                    _logger.warning(
                        "Skipping beta cleanup for project %s in workspace %d (%s)",
                        project,
                        workspace,
                        type(error).__name__,
                    )
                except BackgroundScopeUnavailableError:
                    unavailable_workspaces.add(workspace)
                    _logger.warning("Background principal unavailable in workspace %d", workspace)
                except EnvelopeCipherUnavailableError:
                    _logger.warning(
                        "Skipping beta cleanup for project %s in workspace %d "
                        "while the cipher is unavailable",
                        project,
                        workspace,
                    )
            if run.stopped:
                break
            if leased:
                state["cursor"] = cursor
                if cursor is None:
                    state["projects_complete"] = True
                if run.renew(state) is None or cursor is None:
                    break
            else:
                store.project_sweep_cursor = cursor
                pages += 1
                if cursor is None or pages >= PROJECT_PAGES_PER_PASS:
                    break
            run.pause()
        if not leased:
            # The global lease only coordinates claims. Losing it cannot skip local work.
            if run.out_of_time():
                return run.deleted
            saved = run.renew()
            if saved is None:
                return run.deleted
            leased = True
            state = saved
        if filter_projects is not None or state.get("projects_complete") is True:
            if state.get("claims_complete") is not True:
                _sweep_claims(run, store, state, monotonic)
                if filter_projects is None and state.get("claims_complete") is True:
                    run.renew(state)
        completed = state.get("claims_complete") is True and not run.stopped
        if completed and filter_projects is not None:
            # Hold the lease until the next cycle, preserving any unfinished legacy walk.
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                store.checkpoint_lease(
                    "sweep",
                    holder,
                    int(BETA_RETENTION_INTERVAL_SECONDS),
                    state={"cursor": state["cursor"]} if state.get("cursor") is not None else {},
                )
            leased = False
    finally:
        if leased:
            run.finish(completed=completed)
    return run.deleted


def _claims_cursor(saved: Any) -> tuple[str, int, str | None] | None:
    """A saved claim-walk position: the claim kind, its workspace and the last key in hex."""
    if (
        isinstance(saved, list)
        and len(saved) == 3
        and isinstance(saved[0], str)
        and type(saved[1]) is int
        and -(2**63) <= saved[1] < 2**63 - 1
        and (saved[2] is None or (isinstance(saved[2], str) and _HEX.fullmatch(saved[2])))
    ):
        return saved[0], saved[1], saved[2]
    if saved is not None:
        _logger.warning("Restarting beta claim sweep: cursor has an invalid shape")
    return None


def _sweep_claims(
    run: _Run,
    store: SqlAlchemyBetaFactoryStore,
    state: dict[str, Any],
    monotonic: Callable[[], float],
) -> None:
    """Walk every claim kind's claims, workspace by workspace, until the run stops.

    The position is saved in the lease after each page as ``claims_after``, and
    ``claims_complete`` is set once every kind is walked.
    """
    cursor = _claims_cursor(state.get("claims_after"))
    for name in beta_store.claim_kinds():
        if cursor is not None and name < cursor[0]:
            continue
        resumed = cursor is not None and name == cursor[0]
        workspace: int | None = cursor[1] if cursor is not None and resumed else None
        key: str | None = cursor[2] if cursor is not None and resumed else None
        cursor = None
        while not run.out_of_time():
            if key is None:
                started = monotonic()
                found, workspace = store.next_claim_workspace(name, workspace)
                if run.slow(started):
                    return
                if workspace is None:
                    break
                if found is None:
                    # The seeks ran out between workspaces that hold claims.
                    state["claims_after"] = [name, workspace, None]
                    if run.renew(state) is None:
                        return
                    run.pause()
                    continue
            if workspace is None:
                break
            try:
                run.batch(partial(_claims_page, store, state, name, workspace, key), state=state)
            except BackgroundScopeUnavailableError:
                _logger.warning("Background principal unavailable in workspace %d", workspace)
                state["claims_after"] = [name, workspace, None]
                if run.renew(state) is None:
                    return
                run.pause()
            if run.stopped:
                return
            key = state["claims_after"][2]
        if run.stopped:
            return
    state["claims_complete"] = True


def _claims_page(
    store: SqlAlchemyBetaFactoryStore,
    state: dict[str, Any],
    name: str,
    workspace: int,
    key: str | None,
) -> beta_store.PurgeBatch:
    """Sweep one page under its workspace principal and note where the next starts."""
    with claim_scope(workspace):
        result = store.sweep_claims(name, key)
    state["claims_after"] = [name, workspace, result.cursor[0] if result.cursor else None]
    return result
