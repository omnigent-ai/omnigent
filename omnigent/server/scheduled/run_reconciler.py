"""Scheduled-task run-completion stale backstop (lazy-on-read only).

The fire path (:mod:`omnigent.server.scheduled.fire`) records a
``scheduled_task_runs`` row as ``running`` and returns immediately, WITHOUT
waiting for the agent turn to finish.

**The PRIMARY completion mechanism is event-driven** and lives elsewhere:
:func:`omnigent.server.session_live_state.persist_scheduled_run_completion`,
fired from ``_publish_status`` the instant a fired conversation's turn reaches
a terminal edge, flips the run ``running`` → ``succeeded``/``failed``. It rides
the same long-lived SSE relay that already persists the conversation's
``live_status`` for a browserless scheduled fire, so it needs no live client
and no periodic poll.

This module is the **sole orphan backstop**: a pure age-based force-fail run
on the READ path. Each list or detail read passes at most one page (100) of the
tasks' ``running`` runs past :data:`STALE_RUN_MAX_AGE_SECONDS`, read by
``list_stale_running_runs_for_tasks``, to :func:`force_fail_stale_runs`.
Failed runs drop out of the next read, so later reads clear the rest. With more
than a page of stale runs, a last-run status badge can show ``running`` until a
later read clears it. These routes call :func:`force_fail_stale_runs`:

- ``GET /v1/scheduled-tasks/{id}`` — force-fails a page of that task's stale runs.
- ``GET /v1/scheduled-tasks`` — force-fails a page of the owner's tasks' stale runs.
- ``GET /v1/scheduled-tasks/{id}/runs`` — force-fails stale ``running`` runs in
  the returned history page, whose size is set by the route's ``limit``.

The database scheduler's overlap check applies the same age check to a page of
stale ``running`` runs it cannot read past (``_fail_stale_runs`` in the store),
so a ``skip`` automation is not held up until someone reads its runs.

This is a pure age check — NO conversation I/O on the read path. The idempotent,
conditional :meth:`update_run` (``WHERE status = running``) means a run already
terminal (via the event hook, a fire-time ``skipped``/``failed``, or a prior
read) is never clobbered. There is deliberately NO startup sweep and NO periodic
poll of any cadence: the event hook handles every normal run, and lazy-on-read
reconciles anything a user actually views.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTaskRun
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

# A run still ``running`` longer than this is force-failed with
# ``error_code = "incomplete"`` (host died mid-turn, runner never reported
# completion). Deliberately generous (6h) so a legitimately long agent turn is
# never killed; a stuck-``running`` row is a far milder bug than a
# falsely-``failed`` one.
STALE_RUN_MAX_AGE_SECONDS: int = 6 * 60 * 60

# error_code recorded on the stale-run force-fail path.
STALE_RUN_ERROR_CODE: str = "incomplete"


def force_fail_stale_runs(
    store: ScheduledTaskStore,
    runs: list[ScheduledTaskRun],
    *,
    now: int | None = None,
) -> list[ScheduledTaskRun]:
    """Force-fail ``running`` runs older than the max age; return the list.

    The lazy-on-read orphan backstop, shared by the scheduled-task list and
    detail read endpoints. Pure age check — NO conversation I/O. The age is
    measured from ``fired_at`` (when dispatch actually began), falling back to
    ``scheduled_at`` when a run has no ``fired_at`` (never dispatched). Measuring
    from ``fired_at`` means a run that fired late doesn't get a shortened
    effective window — the 6h clock starts when the turn actually started, not
    when it was scheduled. Only rows past :data:`STALE_RUN_MAX_AGE_SECONDS` are
    touched; the store's conditional :meth:`update_run` (``WHERE status =
    running``) makes it idempotent and safe against a run that just transitioned
    via the event hook. Must be called inside the runs' ``workspace_scope`` (the
    store filters every query on ``current_workspace_id()``); the read endpoints
    already run there.

    The returned list reflects any transition (a force-failed run carries its
    new terminal state) so a caller rendering the runs stays consistent with the
    write; a caller that only needs the side effect can ignore the return.

    :param store: The scheduled-task store to transition runs through.
    :param runs: Candidate runs (typically a task's history, or an owner's
        running runs).
    :param now: Unix epoch seconds to age against; defaults to ``time.time()``.
    :returns: ``runs`` with any stale ``running`` row replaced by its terminal
        form.
    """
    ts = int(time.time()) if now is None else now
    result: list[ScheduledTaskRun] = []
    for run in runs:
        # Age from when dispatch began (fired_at); fall back to scheduled_at for
        # a run that somehow never recorded a fire time.
        age_from = run.fired_at if run.fired_at is not None else run.scheduled_at
        if run.status == "running" and (ts - age_from) >= STALE_RUN_MAX_AGE_SECONDS:
            updated = store.update_run(
                run.id,
                status="failed",
                finished_at=ts,
                error=(
                    "scheduled run did not reach a terminal state within "
                    f"{STALE_RUN_MAX_AGE_SECONDS}s"
                ),
                error_code=STALE_RUN_ERROR_CODE,
            )
            result.append(updated if updated is not None else run)
        else:
            result.append(run)
    return result
