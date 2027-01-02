"""SQLAlchemy-backed scheduled-task store."""

from __future__ import annotations

import builtins
import contextlib
import json
import logging
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from functools import partial
from itertools import batched
from typing import Any, TypeVar, cast
from zoneinfo import ZoneInfo

import zstandard
from cachetools import LRUCache
from sqlalchemy import (
    LargeBinary,
    Select,
    and_,
    asc,
    delete,
    desc,
    func,
    or_,
    select,
    tuple_,
    type_coerce,
    union_all,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult, Row
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from omnigent.db.account_authority import require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import (
    DEFAULT_WORKSPACE_ID,
    SqlHost,
    SqlPreference,
    SqlScheduledTask,
    SqlScheduledTaskRun,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.enum_codecs import (
    SCHEDULED_TASK_RUN_STATUS,
    SCHEDULED_TASK_RUN_TRIGGER_KIND,
    SCHEDULED_TASK_STATE,
    decode_scheduled_task_execution_target,
    decode_scheduled_task_kind,
    decode_scheduled_task_overlap_mode,
    decode_scheduled_task_run_prompt_dispatch,
    decode_scheduled_task_run_status,
    decode_scheduled_task_session_mode,
    decode_scheduled_task_state,
    encode_scheduled_task_execution_target,
    encode_scheduled_task_kind,
    encode_scheduled_task_overlap_mode,
    encode_scheduled_task_run_prompt_dispatch,
    encode_scheduled_task_run_status,
    encode_scheduled_task_run_trigger_kind,
    encode_scheduled_task_session_mode,
    encode_scheduled_task_state,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import ScheduledTask, ScheduledTaskRun
from omnigent.entities.scheduled_task import AGENT_REPORTED_ERROR_CODES, ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import bounded_store_reads_p1_enabled
from omnigent.server.scheduled.rrule import RRuleSearchError
from omnigent.server.scheduled.run_reconciler import (
    STALE_RUN_ERROR_CODE,
    STALE_RUN_MAX_AGE_SECONDS,
)
from omnigent.server.scheduled.schedule import (
    DEFERRED_START_DEADLINE_S,
    EVENT_TRIGGER_KEY_PREFIX,
    FAILURE_PAUSE_COUNT,
    FAILURE_PAUSE_MIN_SPAN_S,
    HOST_OFFLINE_ERROR_CODES,
    PAUSING_STARTUP_ERROR_CODES,
    RATE_LIMITED_STARTUP_ERROR_CODE,
    RETRYABLE_STARTUP_ERROR_CODES,
    continued_sandbox_host_id,
    deferred_start_delay_s,
    earlier_trigger_keys,
    encode_event_trigger,
    events_share_hosts,
    failure_backoff_s,
    fits_reminder,
    is_event_trigger_key,
    is_queued_trigger_key,
    is_trigger_automation,
    join_event_trigger,
    manual_session_id,
    next_scheduled_time,
    occurrence_host_id,
    original_trigger_key,
    retry_attempt,
    retry_trigger_key,
    scheduled_trigger_key,
    split_event_trigger,
    trigger_kind,
)
from omnigent.stores.conversation_store.sqlalchemy_store import _bulk_insert_max_rows
from omnigent.stores.host_store import delete_unused_host_in_session, require_room_for_pinned_task
from omnigent.stores.scheduled_task_store import (
    MAX_TRIGGER_CONFIG_CHARS,
    AdoptOutcome,
    AutomationFailure,
    EventRunOutcome,
    LatestRunSummary,
    ScheduledTaskFirstRunMismatchError,
    ScheduledTaskStore,
    decode_mcp_services,
    decode_task_policies,
    encode_mcp_services,
    encode_task_policies,
)
from omnigent.stores.scheduled_task_store.dispatch import (
    DeletedTaskCursor,
    DispatchCursor,
    TaskCursor,
)
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

# Sentinel meaning "caller did not supply this argument; leave the column unchanged."
# Distinct from None, which means "set the column to NULL."
_UNSET: Any = object()

_UNFINISHED_CLAIM_STATUSES = {
    encode_scheduled_task_run_status(status) for status in ("starting", "running")
}
_FINISHED_RUN_STATUSES = {
    encode_scheduled_task_run_status(status) for status in ("succeeded", "failed", "skipped")
}
_TIMER_KIND = encode_scheduled_task_kind("timer")
# Runs a timer's claim reads and cleans up; one firing at a time leaves at most one.
_TIMER_HISTORY_READ_LIMIT = 2
# Run now requests awaiting a claim; ordered like the expired-claims index.
_PENDING_RUN_FILTER = (
    SqlScheduledTaskRun.status == encode_scheduled_task_run_status("scheduled"),
    SqlScheduledTaskRun.lease_expires_at.is_(None),
    SqlScheduledTaskRun.trigger_key.is_not(None),
)


# Runs in this window count toward an event-triggered task's per-minute cap.
_EVENT_RATE_WINDOW_SECONDS = 60
# Finished event runs a task keeps; older ones are deleted as new events are recorded.
EVENT_RUN_HISTORY_KEEP = 500
# The most older event runs one recording deletes, so a long history is trimmed in steps.
_EVENT_RUN_PRUNE_LIMIT = 100
# The key of an event trigger's per-minute skip marker; pruning deletes these with the
# event runs and their retries.
_RATE_LIMIT_KEY_PREFIX = "rate_limited:"
# How many of a task's waiting retries a claim reads to find one for its host.
_EVENT_RETRY_READ_LIMIT = 20
# Event tasks whose pruning position a store remembers; a forgotten one starts over.
_PRUNE_CURSOR_TASKS = 4_096
# How many of a task's unfinished retries pruning reads to keep their occurrences' runs;
# past that many it deletes nothing.
_PRUNE_RETRY_READ_LIMIT = 200


def _joined_prompt(trigger_config: dict[str, Any] | None, prompt: str) -> str:
    """The stored prompt, refusing a combination the header can't carry as a 400."""
    try:
        return join_event_trigger(trigger_config, prompt)
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc


def _bounded_trigger_config(trigger_config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Check an event trigger's provider and encoded size before it joins the prompt."""
    if trigger_config is None:
        return None
    provider = trigger_config.get("provider")
    if not isinstance(provider, str) or not provider:
        raise ValueError("An event trigger needs a provider.")
    if len(encode_event_trigger(trigger_config)) > MAX_TRIGGER_CONFIG_CHARS:
        raise ValueError(f"An event trigger exceeds {MAX_TRIGGER_CONFIG_CHARS} characters.")
    return dict(trigger_config)


# A retry or queued occurrence only starts for an automation that can still fire; a
# completed one-time task's final occurrence still gets its retries or its queued start.
_RETRYABLE_TASK_STATES = {encode_scheduled_task_state(state) for state in ("active", "completed")}
# Setting ``paused`` on these cancels no Run now request: a paused task's ones came after.
_UNPAUSABLE_STATES = {encode_scheduled_task_state(state) for state in ("paused", "deleted")}
# How many times one pause tries its pausing write, and the most writes between tries
# that skip a page of waiting Run now requests and still leave some waiting.
_PAUSE_ATTEMPTS = 3
_PAUSE_PAGE_WRITES = 20
_PAUSE_UNFINISHED = (
    "More Run now requests are waiting than one pause can cancel; "
    "the automation is not paused yet, so pause it again"
)
_T = TypeVar("_T")
_PENDING, _SKIPPED, _STARTING, _RUNNING = (
    encode_scheduled_task_run_status(status)
    for status in ("scheduled", "skipped", "starting", "running")
)
# A skipped run ran nothing; every other one started, or still can.
_NOT_SKIPPED_STATUSES = tuple(
    encode_scheduled_task_run_status(status)
    for status in ("scheduled", "starting", "running", "succeeded", "failed")
)
_SCHEDULE_KIND, _MANUAL_KIND, _RETRY_KIND = (
    encode_scheduled_task_run_trigger_kind(kind) for kind in ("schedule", "manual", "retry")
)
_UNFINISHED_RETRY_STATUSES = (_PENDING, _STARTING)
_FAILED, _RUNNING, _SUCCEEDED = (
    encode_scheduled_task_run_status(status) for status in ("failed", "running", "succeeded")
)
_STARTED_RUN_STATUSES = frozenset({_RUNNING, _SUCCEEDED})
# Failures of the start itself, even in a run whose prompt was already saved or on its way.
_FAILED_START_CODES = RETRYABLE_STARTUP_ERROR_CODES | {"runner_start_failed", "startup_expired"}
# Newest runs read to count failed starts in a row. Many retries in between can make the
# count fall short, which only shortens the wait.
_FAILED_STARTS_READ_LIMIT = 50
_NOT_DISPATCHED, _DISPATCHED = (
    encode_scheduled_task_run_prompt_dispatch(state) for state in ("not_started", "started")
)
_SKIP_MODE, _QUEUE_MODE = (encode_scheduled_task_overlap_mode(mode) for mode in ("skip", "queue"))
# How many of a task's ``running`` runs the overlap check reads for one that is not stale.
_RUNNING_RUN_READ_LIMIT = 20
# Most stale running runs one read-time check reads.
_RUNNING_RUN_PAGE_SIZE = 100
# Most task ids one run lookup puts in its ``IN`` list.
_TASK_ID_BATCH_SIZE = 500


def _seek_task_status(stmt: Select[Any]) -> Select[Any]:
    """Pin MySQL to the (task, status, kind) index for a read of one task's runs by status.

    Unpinned, MySQL can read the workspace's whole PRIMARY range and filter it.
    """
    return stmt.with_hint(
        SqlScheduledTaskRun, "FORCE INDEX (ix_scheduled_task_runs_task_status)", "mysql"
    )


def _trigger_kind_code(trigger_key: str) -> int | None:
    """The ``trigger_kind`` code stored with a run keyed *trigger_key*."""
    kind = trigger_kind(trigger_key)
    return None if kind is None else encode_scheduled_task_run_trigger_kind(kind)


def _waiting_retry(
    session: Session, task: SqlScheduledTask, *, current: bool = False
) -> SqlScheduledTaskRun | None:
    """The task's retry that has not started; ``_schedule_retry`` records one at a time.

    *current* makes it a locking read, for a transaction that read anything before it
    took the task lock: a MySQL REPEATABLE READ snapshot from then would miss a retry
    recorded since.
    """
    stmt = _seek_task_status(
        select(SqlScheduledTaskRun)
        .where(
            SqlScheduledTaskRun.workspace_id == task.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
            SqlScheduledTaskRun.status == _PENDING,
            SqlScheduledTaskRun.trigger_kind == _RETRY_KIND,
        )
        .limit(1)
    )
    if current:
        stmt = stmt.with_for_update()
    return session.scalars(stmt).first()


def _occurrence_due_at(session: Session, run: SqlScheduledTaskRun) -> int | None:
    """When the occurrence *run* tries was due: its own date, or its first run's for a retry.

    ``None`` when a retry's first run is gone.
    """
    assert run.trigger_key is not None  # guarded by the caller
    if retry_attempt(run.trigger_key) == 0:
        return run.scheduled_at
    return session.scalar(
        select(SqlScheduledTaskRun.scheduled_at).where(
            SqlScheduledTaskRun.workspace_id == run.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == run.scheduled_task_id,
            SqlScheduledTaskRun.trigger_key == original_trigger_key(run.trigger_key),
        )
    )


def _rate_limited_tries_before(
    session: Session, run: SqlScheduledTaskRun, *, current: bool = False
) -> tuple[int, bool]:
    """How many earlier tries of *run*'s occurrence were rate-limited startups, and whether
    the one just before *run* was, which makes *run* a deferred start.

    *current* makes it a locking read, as for :func:`_waiting_retry`.
    """
    assert run.trigger_key is not None  # guarded by the caller
    earlier = earlier_trigger_keys(run.trigger_key)
    if not earlier:
        return 0, False
    stmt = select(SqlScheduledTaskRun.trigger_key).where(
        SqlScheduledTaskRun.workspace_id == run.workspace_id,
        SqlScheduledTaskRun.scheduled_task_id == run.scheduled_task_id,
        SqlScheduledTaskRun.trigger_key.in_(earlier),
        SqlScheduledTaskRun.error_code == RATE_LIMITED_STARTUP_ERROR_CODE,
    )
    if current:
        stmt = stmt.with_for_update()
    limited = set(session.scalars(stmt))
    return len(limited), earlier[-1] in limited


def _has_retry_left(session: Session, task: SqlScheduledTask, run: SqlScheduledTaskRun) -> bool:
    """Whether ``max_retries`` allows another ordinary retry of *run*'s occurrence.

    Deferred starts don't count toward it.
    """
    attempt = retry_attempt(run.trigger_key)
    if attempt < task.max_retries:
        return True
    deferred, _ = _rate_limited_tries_before(session, run)
    return attempt - deferred < task.max_retries


def _past_retry_limit(
    session: Session, task: SqlScheduledTask, run: SqlScheduledTaskRun, *, current: bool = False
) -> bool:
    """Whether *run*, a waiting try, is an ordinary retry beyond the task's ``max_retries``.

    A deferred start never is, and earlier deferred starts don't count toward the limit.
    *current* reads the earlier tries as :func:`_waiting_retry` reads the waiting one.
    """
    attempt = retry_attempt(run.trigger_key)
    if attempt <= task.max_retries:
        return False
    deferred, deferred_start = _rate_limited_tries_before(session, run, current=current)
    return not deferred_start and attempt - deferred > task.max_retries


def _has_later_occurrence(session: Session, run: SqlScheduledTaskRun) -> bool:
    """Whether a scheduled occurrence due after the one *run* tries was recorded and not skipped.

    A skipped one ran nothing, so it doesn't stand in for a retry of *run*. A retry has
    its own date, so its occurrence's time comes from the run it retries; with that run
    gone, the answer is yes.
    """
    first_due = _occurrence_due_at(session, run)
    if first_due is None:
        return True
    later = session.scalar(
        _seek_task_status(select(SqlScheduledTaskRun.id))
        .where(
            SqlScheduledTaskRun.workspace_id == run.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == run.scheduled_task_id,
            SqlScheduledTaskRun.status.in_(_NOT_SKIPPED_STATUSES),
            SqlScheduledTaskRun.trigger_kind == _SCHEDULE_KIND,
            SqlScheduledTaskRun.scheduled_at > first_due,
        )
        .limit(1)
    )
    return later is not None


def _schedule_retry(
    session: Session, task: SqlScheduledTask, run: SqlScheduledTaskRun, now: int
) -> bool:
    """Record the next try of *run*'s occurrence if the task has a retry left.

    The retry is due at once. A rate-limited startup, which never began, is instead
    deferred whatever ``max_retries`` allows: due after a jittered, growing delay,
    until ``DEFERRED_START_DEADLINE_S`` after the occurrence. Deferred starts don't use
    up the task's retries. Either is left out when the task's next occurrence is due
    or already started, since that occurrence runs the prompt anyway, and when
    another retry is still waiting. The caller holds the task lock.

    :returns: Whether a retry of *run*'s occurrence now waits, for an event run, whose
        retry the runs claimed with it can wait for. Other runs return ``False``.
    """
    deferred = run.error_code == RATE_LIMITED_STARTUP_ERROR_CODE
    if run.trigger_key is not None and is_event_trigger_key(run.trigger_key):
        return _schedule_event_retry(session, task, run, now, deferred=deferred)
    if (
        run.trigger_key is None
        or task.kind == _TIMER_KIND
        or task.state not in _RETRYABLE_TASK_STATES
        or (not deferred and not _has_retry_left(session, task, run))
    ):
        return False
    retry_at = now
    if deferred:
        retry_at = now + int(deferred_start_delay_s(retry_attempt(run.trigger_key) + 1))
        due_at = _occurrence_due_at(session, run)
        if due_at is None or retry_at >= due_at + DEFERRED_START_DEADLINE_S:
            return False
        # Saved a second after it's due, like an ordinary retry, so the claim check's
        # one-second allowance starts it on time rather than early.
        retry_at += 1
    # Dated after the run it retries, so the two never sort the other way round.
    retry_at = max(retry_at, run.scheduled_at + 1)
    if task.next_run_at is not None and retry_at >= task.next_run_at:
        return False
    if _has_later_occurrence(session, run) or _waiting_retry(session, task) is not None:
        return False
    trigger_key = retry_trigger_key(run.trigger_key)
    session.add(
        SqlScheduledTaskRun(
            workspace_id=run.workspace_id,
            id=uuid.uuid4().hex,
            scheduled_task_id=task.id,
            status=_PENDING,
            scheduled_at=retry_at,
            trigger_key=trigger_key,
            trigger_kind=_RETRY_KIND,
            host_id=occurrence_host_id(_to_entity(task), trigger_key),
        )
    )
    return False


def _schedule_event_retry(
    session: Session, task: SqlScheduledTask, run: SqlScheduledTaskRun, now: int, *, deferred: bool
) -> bool:
    """Record the next try of an event run: each event is its own occurrence.

    No later occurrence delivers an event, so the task's placeholder rule and its
    other events' runs and retries don't stand in for this one; only a retry of
    this same event already recorded does. The caller holds the task lock.

    :returns: Whether a retry of this event now waits, recorded here or before.
    """
    assert run.trigger_key is not None  # guarded by the caller
    if task.state not in _RETRYABLE_TASK_STATES or (
        not deferred and not _has_retry_left(session, task, run)
    ):
        return False
    retry_at = now
    if deferred:
        retry_at = now + int(deferred_start_delay_s(retry_attempt(run.trigger_key) + 1))
        due_at = _occurrence_due_at(session, run)
        if due_at is None or retry_at >= due_at + DEFERRED_START_DEADLINE_S:
            return False
        retry_at += 1
    retry_at = max(retry_at, run.scheduled_at + 1)
    trigger_key = retry_trigger_key(run.trigger_key)
    exists = session.scalar(
        select(SqlScheduledTaskRun.id)
        .where(
            SqlScheduledTaskRun.workspace_id == run.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
            SqlScheduledTaskRun.trigger_key == trigger_key,
        )
        .limit(1)
    )
    if exists is not None:
        return True
    session.add(
        SqlScheduledTaskRun(
            workspace_id=run.workspace_id,
            id=uuid.uuid4().hex,
            scheduled_task_id=task.id,
            status=_PENDING,
            scheduled_at=retry_at,
            trigger_key=trigger_key,
            trigger_kind=_RETRY_KIND,
            # The retry keeps the host the event's run was recorded for.
            host_id=occurrence_host_id(_to_entity(task), trigger_key),
        )
    )
    return True


def _ordered_run_ids(count: int) -> Iterator[str]:
    """*count* run ids that sort in the order given, after ids made earlier.

    Events matched within the same second share a ``scheduled_at``; their ids keep the
    order they happened in. Like a UUIDv7: milliseconds, then a sequence, then random bits.
    """
    millis = time.time_ns() // 1_000_000
    for sequence in range(count):
        yield f"{millis & 0xFFFFFFFFFFFF:012x}{sequence & 0xFFFF:04x}{secrets.token_hex(8)}"


def _record_rate_limit_skip(
    session: Session, task: ScheduledTask, now: int, max_runs_per_minute: int
) -> None:
    """Record the minute's one visible skip for events dropped by the cap, once."""
    limit_key = f"rate_limited:{now // _EVENT_RATE_WINDOW_SECONDS}"
    if (
        session.scalar(
            select(SqlScheduledTaskRun.id).where(
                SqlScheduledTaskRun.workspace_id == task.workspace_id,
                SqlScheduledTaskRun.scheduled_task_id == task.id,
                SqlScheduledTaskRun.trigger_key == limit_key,
            )
        )
        is not None
    ):
        return
    session.add(
        SqlScheduledTaskRun(
            workspace_id=task.workspace_id,
            id=uuid.uuid4().hex,
            scheduled_task_id=task.id,
            status=encode_scheduled_task_run_status("skipped"),
            scheduled_at=now,
            finished_at=now,
            trigger_key=limit_key,
            error=(
                f"The automation started {max_runs_per_minute} runs in a "
                "minute; later events in this minute were dropped."
            ),
            error_code="rate_limited",
        )
    )


def _insert_skipping_recorded(dialect: str, rows: list[dict[str, Any]]) -> Any:
    """A multi-row insert of event runs that leaves an already recorded key as it is.

    The task lock keeps writers of this release apart; this also covers a writer that
    recorded the same event without it.
    """
    if dialect == "mysql":
        # ``status = status`` keeps the stored row.
        return (
            mysql_insert(SqlScheduledTaskRun)
            .values(rows)
            .on_duplicate_key_update(status=SqlScheduledTaskRun.status)
        )
    insert = sqlite_insert if dialect in ("sqlite", "cloudflare_d1") else pg_insert
    return insert(SqlScheduledTaskRun).values(rows).on_conflict_do_nothing()


def _prune_event_runs(
    session: Session,
    dialect: str,
    workspace_id: int,
    task_id: str,
    after: tuple[int, str] | None,
) -> tuple[int, str] | None:
    """Delete finished event runs older than the task's newest :data:`EVENT_RUN_HISTORY_KEEP`.

    Bounded by the ``(workspace, task, scheduled_at, id)`` index: one read finds the
    run that many places from the newest, then one page of at most
    :data:`_EVENT_RUN_PRUNE_LIMIT` runs older than it, from *after* on, is read and its
    finished event runs are deleted by id. Other runs, such as Run now requests, are
    kept and count toward the newest ones. So is every run of an occurrence whose retry
    has yet to start or finish: that retry reads the first run's due time and the
    earlier tries. One read of at most :data:`_PRUNE_RETRY_READ_LIMIT` of the task's
    unfinished retries, by the ``(workspace, task, status, trigger_kind, ...)`` index,
    names them; with more, the page deletes nothing. A deleted run frees its key, so
    an event replayed after that many newer ones could be recorded again.

    :param after: Where the previous call's page ended, or ``None`` to start from the
        task's oldest run.
    :returns: Where the next call carries on, or ``None`` once a page reached the end.
    """
    order = (SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.id)
    task_runs = (
        SqlScheduledTaskRun.workspace_id == workspace_id,
        SqlScheduledTaskRun.scheduled_task_id == task_id,
    )
    cutoff = session.execute(
        select(*order)
        .where(*task_runs)
        .order_by(SqlScheduledTaskRun.scheduled_at.desc(), SqlScheduledTaskRun.id.desc())
        .offset(EVENT_RUN_HISTORY_KEEP)
        .limit(1)
    ).first()
    if cutoff is None:
        return None
    page = select(*order, SqlScheduledTaskRun.status, SqlScheduledTaskRun.trigger_key).where(
        *task_runs, keyset_after(dialect, order, tuple(cutoff), inclusive=True, descending=True)
    )
    if after is not None:
        page = page.where(keyset_after(dialect, order, after))
    rows = session.execute(page.order_by(*order).limit(_EVENT_RUN_PRUNE_LIMIT)).all()
    candidates = [
        row
        for row in rows
        if row.status in _FINISHED_RUN_STATUSES
        and row.trigger_key is not None
        and (
            is_event_trigger_key(row.trigger_key)
            or row.trigger_key.startswith(_RATE_LIMIT_KEY_PREFIX)
        )
    ]
    # A retry still to start needs its occurrence's first run (its due time) and its
    # earlier tries (how many were deferred), so an occurrence with one keeps them all.
    unfinished: list[str | None] = []
    if candidates:
        # One ordered seek per status on the task-status index, so the read examines
        # at most the limit however much finished history the task has.
        for status in _UNFINISHED_RETRY_STATUSES:
            unfinished += session.scalars(
                select(SqlScheduledTaskRun.trigger_key)
                .where(
                    *task_runs,
                    SqlScheduledTaskRun.status == status,
                    SqlScheduledTaskRun.trigger_kind == _RETRY_KIND,
                )
                .order_by(SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.id)
                .limit(_PRUNE_RETRY_READ_LIMIT + 1 - len(unfinished))
            ).all()
            if len(unfinished) > _PRUNE_RETRY_READ_LIMIT:
                break
    if len(unfinished) > _PRUNE_RETRY_READ_LIMIT:
        # Too many to tell which occurrences they keep: delete nothing this time.
        candidates = []
    kept = {original_trigger_key(key) for key in unfinished if key is not None}
    stale = [
        row.id for row in candidates if original_trigger_key(row.trigger_key or "") not in kept
    ]
    if stale:
        session.execute(
            delete(SqlScheduledTaskRun).where(
                SqlScheduledTaskRun.workspace_id == workspace_id,
                SqlScheduledTaskRun.id.in_(stale),
            )
        )
    if len(rows) < _EVENT_RUN_PRUNE_LIMIT:
        return None
    return rows[-1].scheduled_at, rows[-1].id


def _claim_pending_in(
    session: Session,
    *,
    run: ScheduledTaskRun,
    now: int,
    lease_seconds: int,
    queued_task: ScheduledTask | None,
    behind_event_retry: bool = False,
) -> tuple[ScheduledTask, ScheduledTaskRun] | None:
    """Claim *run* in *session*; the write :meth:`claim_pending_run` describes.

    With *behind_event_retry*, an event's first try stays pending while a retry of
    another event of the task waits for the same host: that retry delivers it.
    """
    task = session.get(
        SqlScheduledTask, (run.workspace_id, run.scheduled_task_id), with_for_update=True
    )
    row = session.get(SqlScheduledTaskRun, (run.workspace_id, run.id), with_for_update=True)
    if (
        row is None
        or row.status != encode_scheduled_task_run_status("scheduled")
        or row.trigger_key is None
    ):
        return None
    if task is None or task.state == encode_scheduled_task_state("deleted"):
        row.status = encode_scheduled_task_run_status("skipped")
        row.finished_at = now
        row.error = "The automation was deleted before this run started."
        row.error_code = "task_deleted"
        _purge_finished_deleted_task(session, task, row)
        return None
    attempt = retry_attempt(row.trigger_key)
    queued = is_queued_trigger_key(row.trigger_key)
    snapshot = _to_entity(task)
    if is_event_trigger_key(row.trigger_key) and (
        snapshot.state != "active" or snapshot.trigger_config is None
    ):
        # Unlike Run now, an event no longer starts a paused task or one
        # whose event trigger was removed after the event was recorded.
        row.status = encode_scheduled_task_run_status("skipped")
        row.finished_at = now
        row.error = "The automation was paused or changed before this event's run started."
        row.error_code = "trigger_inactive"
        return None
    authorized_session = manual_session_id(row.trigger_key)
    if authorized_session is not None and (
        snapshot.session_id != authorized_session or snapshot.session_mode != "continue"
    ):
        _skip_run(row, now, "authorized_session_changed")
        return None
    if queued and snapshot != queued_task:
        # The scheduler decided on an older task; its next poll decides again.
        return None
    if (attempt > 0 or queued) and task.state not in _RETRYABLE_TASK_STATES:
        _skip_run(row, now, "task_paused")
        return None
    if _past_retry_limit(session, task, row):
        _skip_run(row, now, "retry_cancelled")
        return None
    if (
        attempt > 0
        and task.next_run_at is not None
        and task.next_run_at <= now
        and not is_event_trigger_key(row.trigger_key)
    ):
        # That occurrence takes its place, even if another replica records it later.
        # An event task's rule is a placeholder that delivers no event, so its
        # retries are not replaced.
        _skip_run(row, now, "retry_superseded")
        return None
    host_id = occurrence_host_id(snapshot, row.trigger_key)
    if host_id != row.host_id:
        # The task's target changed after the request; leave the run for
        # the replica that owns its new host.
        row.host_id = host_id
        return None
    if (
        behind_event_retry
        and attempt == 0
        and is_event_trigger_key(row.trigger_key)
        and events_share_hosts(snapshot)
        and _event_retry_may_be_waiting(session, task, host_id)
    ):
        return None
    if queued:
        if task.overlap_mode == _QUEUE_MODE:
            running_since = now - STALE_RUN_MAX_AGE_SECONDS
            unfinished = _has_unfinished_run(session, task.workspace_id, task.id, running_since)
            if unfinished is None:
                # Stale runs may hide a newer one: clear a page, decide on a later poll.
                _fail_stale_runs(session, task, running_since)
            if unfinished is not False:
                # A run started since the scheduler looked, such as a retry on
                # another replica, or the check can't tell yet.
                return None
        # An older retry must not start beside the occurrence that replaced it.
        _supersede_waiting_retry(session, task, now)
    row.status = encode_scheduled_task_run_status("starting")
    row.fired_at = now
    row.lease_expires_at = now + lease_seconds
    row.prompt_dispatch = _NOT_DISPATCHED
    return snapshot, _run_to_entity(row)


def _event_retry_may_be_waiting(
    session: Session, task: SqlScheduledTask, host_id: str | None
) -> bool:
    """Whether a retry of one of the task's events may still be waiting for *host_id*.

    Reads at most :data:`_EVENT_RETRY_READ_LIMIT` + 1 of the task's waiting retries, by
    the ``(workspace, task, status, trigger_kind, scheduled_at, id)`` index, which holds
    no host. The task's events share one host, so the first is nearly always it. When
    the page holds none for *host_id* but more retries follow it, one of those may be
    such a retry: retries due later keep the host they were recorded for until a claim
    moves them. That answers ``True``, so the first try waits rather than going out
    alone; only a search that saw every waiting retry answers ``False``.
    """
    rows = session.execute(
        select(
            SqlScheduledTaskRun.id, SqlScheduledTaskRun.host_id, SqlScheduledTaskRun.trigger_key
        )
        .where(
            SqlScheduledTaskRun.workspace_id == task.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
            SqlScheduledTaskRun.status == _PENDING,
            SqlScheduledTaskRun.trigger_kind == _RETRY_KIND,
        )
        .order_by(SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.id)
        .limit(_EVENT_RETRY_READ_LIMIT + 1)
    ).all()
    # Only an event's retry can take the waiting events along; a Run now retry can't.
    if any(
        row.host_id == host_id and is_event_trigger_key(row.trigger_key or "")
        for row in rows[:_EVENT_RETRY_READ_LIMIT]
    ):
        return True
    return len(rows) > _EVENT_RETRY_READ_LIMIT


def _claim_event_followers(
    session: Session, leader: ScheduledTaskRun, *, now: int, limit: int
) -> list[ScheduledTaskRun]:
    """Claim up to *limit* more pending events of *leader*'s task under its lease.

    Reads the task's *limit* + 1 oldest pending first tries by the
    ``(workspace, task, status, trigger_kind, scheduled_at, id)`` index, and claims those
    that are events recorded for the leader's host. Any other (another host's, a
    request from a release without ``trigger_kind``) is left for a later claim.
    """
    if limit <= 0:
        return []
    rows = session.scalars(
        select(SqlScheduledTaskRun)
        .where(
            SqlScheduledTaskRun.workspace_id == leader.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == leader.scheduled_task_id,
            SqlScheduledTaskRun.status == _PENDING,
            SqlScheduledTaskRun.trigger_kind.is_(None),
        )
        .order_by(SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.id)
        .limit(limit + 1)
        .with_for_update()
    ).all()
    joined = [
        row
        for row in rows
        if row.id != leader.id
        and row.lease_expires_at is None
        and row.host_id == leader.host_id
        and row.trigger_key is not None
        and row.trigger_key.startswith(EVENT_TRIGGER_KEY_PREFIX)
    ][:limit]
    for row in joined:
        row.status = _STARTING
        row.fired_at = now
        row.lease_expires_at = leader.lease_expires_at
        row.prompt_dispatch = _NOT_DISPATCHED
    return [_run_to_entity(row) for row in joined]


def _mirror_on_followers(
    session: Session,
    leader: SqlScheduledTaskRun,
    follower_ids: Sequence[str],
    *,
    lease_expires_at: int | None,
    status: str,
    returned: bool,
    timestamp: int,
) -> None:
    """Give the runs claimed with *leader* the outcome its transition just recorded.

    A transition that keeps it ``starting`` (attaching its session) leaves them as they
    are.

    *lease_expires_at* is the lease they shared with it before; a run whose lease no
    longer matches was taken by recovery and is left alone. A run that joined a
    delivered prompt that started a session finishes ``succeeded``, since that session
    keeps only the leader ``running``. After a failure whose retry now waits, they are
    pending runs again, and the retry delivers them; without one, they fail with it.
    """
    if not follower_ids or lease_expires_at is None or status == "starting":
        # Attaching its session leaves them without one until the outcome. Recovery takes
        # a run without one as undelivered (unsent, or failed once dispatch began) on
        # every release, so none of them can be recovered as ``running`` beside it.
        return
    rows = session.scalars(
        select(SqlScheduledTaskRun)
        .where(
            SqlScheduledTaskRun.workspace_id == leader.workspace_id,
            SqlScheduledTaskRun.id.in_(list(follower_ids)),
            SqlScheduledTaskRun.status == _STARTING,
            SqlScheduledTaskRun.lease_expires_at == lease_expires_at,
        )
        .with_for_update()
    ).all()
    for row in rows:
        if returned:
            row.status = _PENDING
            row.lease_expires_at = None
            row.fired_at = None
            row.prompt_dispatch = None
            row.conversation_id = None
            continue
        row.status = encode_scheduled_task_run_status(
            "succeeded" if status == "running" else status
        )
        row.lease_expires_at = None
        row.conversation_id = leader.conversation_id
        row.finished_at = timestamp
        row.error = leader.error
        row.error_code = leader.error_code


def _began(run: SqlScheduledTaskRun | Row[Any]) -> int:
    """When a run started, which is what the stale-run backstop ages it from."""
    return run.scheduled_at if run.fired_at is None else run.fired_at


def _fail_stale_run(run: SqlScheduledTaskRun, now: int) -> None:
    """Fail a ``running`` run past the stale-run age, as the read-time backstop does."""
    run.status = encode_scheduled_task_run_status("failed")
    run.finished_at = now
    run.error_code = STALE_RUN_ERROR_CODE
    run.error = f"scheduled run did not reach a terminal state within {STALE_RUN_MAX_AGE_SECONDS}s"


def _fail_stale_runs(session: Session, task: SqlScheduledTask, running_since: int) -> None:
    """Fail a page of the task's stale ``running`` runs, so the overlap check reads past them.

    The caller holds the task lock.
    """
    page = session.scalars(
        _seek_task_status(select(SqlScheduledTaskRun))
        .where(
            SqlScheduledTaskRun.workspace_id == task.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
            SqlScheduledTaskRun.status == _RUNNING,
        )
        .limit(_RUNNING_RUN_READ_LIMIT)
        .with_for_update()
    )
    timestamp = now_epoch()
    for run in page:
        if _began(run) <= running_since:
            _fail_stale_run(run, timestamp)


def _has_unfinished_run(
    session: Session, workspace_id: int, task_id: str, running_since: int
) -> bool | None:
    """Whether a run of the task is starting, running, or a Run now request yet to start.

    A ``running`` run that began at or before *running_since* is stale and doesn't
    count. Every read is a seek that stops at its limit, so a full page of stale
    ``running`` runs could hide a newer one: the answer is then ``None``, until
    ``_fail_stale_runs`` has cleared the page.
    """

    def runs(*where: ColumnElement[bool], limit: int = 1) -> Sequence[Row[Any]]:
        return session.execute(
            _seek_task_status(
                select(SqlScheduledTaskRun.fired_at, SqlScheduledTaskRun.scheduled_at)
            )
            .where(
                SqlScheduledTaskRun.workspace_id == workspace_id,
                SqlScheduledTaskRun.scheduled_task_id == task_id,
                *where,
            )
            .limit(limit)
        ).all()

    if (
        runs(SqlScheduledTaskRun.status == _STARTING)
        or runs(
            SqlScheduledTaskRun.status == _PENDING,
            SqlScheduledTaskRun.trigger_kind == _MANUAL_KIND,
        )
        # A request saved before ``trigger_kind``, or by a server from before it, has
        # none. Every pending run was a Run now request then.
        or runs(SqlScheduledTaskRun.status == _PENDING, SqlScheduledTaskRun.trigger_kind.is_(None))
    ):
        return True
    running = runs(SqlScheduledTaskRun.status == _RUNNING, limit=_RUNNING_RUN_READ_LIMIT)
    if any(_began(run) > running_since for run in running):
        return True
    return None if len(running) == _RUNNING_RUN_READ_LIMIT else False


def _skipped_run_values(now: int, error_code: str) -> dict[str, Any]:
    """Columns of a run that never started; the code is the whole reason, so no error text."""
    return {"status": _SKIPPED, "finished_at": now, "error_code": error_code}


def _skip_run(run: SqlScheduledTaskRun, now: int, error_code: str) -> None:
    """Record that the pending *run* never started."""
    for column, value in _skipped_run_values(now, error_code).items():
        setattr(run, column, value)


def _has_queued_run(session: Session, workspace_id: int, task_id: str) -> bool:
    """Whether an occurrence of the task is queued; the task has at most one."""
    queued = session.scalar(
        _seek_task_status(select(SqlScheduledTaskRun.id))
        .where(
            SqlScheduledTaskRun.workspace_id == workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task_id,
            SqlScheduledTaskRun.status == _PENDING,
            SqlScheduledTaskRun.trigger_kind == _SCHEDULE_KIND,
        )
        .limit(1)
    )
    return queued is not None


def _supersede_waiting_retry(session: Session, task: SqlScheduledTask, now: int) -> None:
    """Skip the task's retry that has not started: its next occurrence runs instead."""
    retry = _waiting_retry(session, task)
    if retry is not None:
        _skip_run(retry, now, "retry_superseded")


def _drop_ruled_out_retry(session: Session, task: SqlScheduledTask, now: int) -> None:
    """Skip the task's waiting retry if a pause or a lower ``max_retries`` now rules it out.

    Done with the edit rather than when the retry is claimed, so none is left for a
    scheduler from before retries, which starts every pending run unchecked. The
    caller holds the task lock.
    """
    # ``update`` reads the task's owner before it locks the task.
    retry = _waiting_retry(session, task, current=True)
    if retry is None:
        return
    if task.state not in _RETRYABLE_TASK_STATES:
        _skip_run(retry, now, "task_paused")
    elif _past_retry_limit(session, task, retry, current=True):
        _skip_run(retry, now, "retry_cancelled")


def _drop_queued_run(session: Session, task: SqlScheduledTask, now: int, error_code: str) -> None:
    """Skip the occurrence queued for a task that was just paused or moved to ``skip``.

    With the edit, like a waiting retry: a scheduler from before queuing starts a
    queued run at once, whatever its task's state. The caller holds the task lock.
    """
    queued = session.scalars(
        _seek_task_status(select(SqlScheduledTaskRun))
        .where(
            SqlScheduledTaskRun.workspace_id == task.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
            SqlScheduledTaskRun.status == _PENDING,
            SqlScheduledTaskRun.trigger_kind == _SCHEDULE_KIND,
        )
        .limit(1)
        # A current read, as for the waiting retry: ``update`` read before it locked.
        .with_for_update()
    ).first()
    if queued is not None:
        _skip_run(queued, now, error_code)


# A request saved before ``trigger_kind`` has none.
_REQUEST_KINDS = (_MANUAL_KIND, None)


def _waiting_requests(
    workspace_id: int, task_id: str, kind: int | None
) -> tuple[ColumnElement[bool], ...]:
    """Match a task's Run now requests of one trigger kind that have not started."""
    return (
        SqlScheduledTaskRun.workspace_id == workspace_id,
        SqlScheduledTaskRun.scheduled_task_id == task_id,
        SqlScheduledTaskRun.status == _PENDING,
        SqlScheduledTaskRun.trigger_kind == kind
        if kind is not None
        else SqlScheduledTaskRun.trigger_kind.is_(None),
    )


def _skip_waiting_requests(session: Session, task: SqlScheduledTask, now: int, limit: int) -> bool:
    """Skip up to *limit* of a task's waiting Run now requests per kind; True if none is left.

    The caller holds the task lock, which a new request also takes.
    """
    drained = True
    for kind in _REQUEST_KINDS:
        waiting = list(
            session.scalars(
                select(SqlScheduledTaskRun)
                .where(*_waiting_requests(task.workspace_id, task.id, kind))
                .order_by(SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.id)
                .limit(limit + 1)
                .with_for_update()
            )
        )
        drained = drained and len(waiting) <= limit
        for run in waiting[:limit]:
            _skip_run(run, now, "task_paused")
    return drained


class _RequestsStillWaiting(Exception):
    """A pausing write found more waiting Run now requests than it may skip."""


def _is_skipped_retry(status: int, trigger_kind: int | None) -> bool:
    """Whether a run with these columns is a retry that never started."""
    return status == _SKIPPED and trigger_kind == _RETRY_KIND


def _passes_over_newest(status: int, trigger_kind: int | None, error_code: str | None) -> bool:
    """Whether the latest-run reads look past this newest run to the one before it.

    A retry skipped because its host was offline is kept: it says how the task went, so
    the reads need no extra lookups for it.
    """
    return _is_skipped_retry(status, trigger_kind) and error_code not in HOST_OFFLINE_ERROR_CODES


# Every status and trigger kind a run can have, apart from a retry that never started.
# A run from before ``trigger_kind`` has none.
_LATEST_RUN_CLASSES = tuple(
    (status, kind)
    for status in SCHEDULED_TASK_RUN_STATUS.values()
    for kind in (None, *SCHEDULED_TASK_RUN_TRIGGER_KIND.values())
    if not _is_skipped_retry(status, kind)
)
# A retry skipped for an offline host is a fallback too, but only among the task's newest
# skipped retries: error_code is not indexed, so the search is capped at this many.
_OFFLINE_RETRY_LOOKBACK = 20


def _newest_offline_skipped_retry(workspace_id: int, task_id: str) -> Select[Any]:
    """The retries skipped for an offline host among the task's newest skipped retries.

    The caller takes the newest, so this needs no sort of its own.
    """
    recent_skipped_retries = _newest_run(
        workspace_id,
        task_id,
        SqlScheduledTaskRun.status == _SKIPPED,
        SqlScheduledTaskRun.trigger_kind == _RETRY_KIND,
        limit=_OFFLINE_RETRY_LOOKBACK,
    ).subquery()
    return select(recent_skipped_retries).where(
        recent_skipped_retries.c.error_code.in_(sorted(HOST_OFFLINE_ERROR_CODES))
    )


def _newest_run(
    workspace_id: int, task_id: str, *where: ColumnElement[bool], limit: int = 1
) -> Select[Any]:
    """A read of the task's newest *limit* runs that match *where*, one by default."""
    stmt = (
        select(
            SqlScheduledTaskRun.id,
            SqlScheduledTaskRun.scheduled_task_id,
            SqlScheduledTaskRun.status,
            SqlScheduledTaskRun.trigger_kind,
            SqlScheduledTaskRun.conversation_id,
            SqlScheduledTaskRun.scheduled_at,
            SqlScheduledTaskRun.finished_at,
            SqlScheduledTaskRun.error_code,
        )
        .where(
            SqlScheduledTaskRun.workspace_id == workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task_id,
            *where,
        )
        .order_by(SqlScheduledTaskRun.scheduled_at.desc(), SqlScheduledTaskRun.id.desc())
        .limit(limit)
    )
    if where:
        return _seek_task_status(stmt)
    return stmt.with_hint(
        SqlScheduledTaskRun, "FORCE INDEX (ix_scheduled_task_runs_scheduled_task_id)", "mysql"
    )


def _latest_run(
    session: Session,
    workspace_id: int,
    task_id: str,
    *,
    newest: Row[Any] | None = None,
) -> Row[Any] | None:
    """The task's newest run, passing over retries that never started.

    The failure behind such a retry is the newest run that says how the task went.
    Each is dated after the run it would have retried, and runs dated in the same
    second sort by ID, so nothing bounds how many are newer than that run. When the
    newest run is one, this seeks ``ix_scheduled_task_runs_task_status`` once per
    other status and kind, and once for offline-skipped retries among the task's newest
    ``_OFFLINE_RETRY_LOOKBACK`` skipped retries, and returns the newest. An offline skip
    with that many newer skipped retries is passed over, so the read returns the run
    behind it.
    """
    if newest is None:
        newest = session.execute(_newest_run(workspace_id, task_id)).first()
    if newest is None or not _is_skipped_retry(newest.status, newest.trigger_kind):
        return newest
    candidates = session.execute(
        union_all(
            *(
                select(
                    _newest_run(
                        workspace_id,
                        task_id,
                        SqlScheduledTaskRun.status == status,
                        SqlScheduledTaskRun.trigger_kind.is_(None)
                        if kind is None
                        else SqlScheduledTaskRun.trigger_kind == kind,
                    ).subquery()
                )
                for status, kind in _LATEST_RUN_CLASSES
            ),
            select(_newest_offline_skipped_retry(workspace_id, task_id).subquery()),
        )
    ).all()
    return max(candidates, key=lambda run: (run.scheduled_at, run.id), default=newest)


def _failed_starts_in_a_row(session: Session, task: SqlScheduledTask) -> tuple[int, int]:
    """How many of the task's scheduled runs in a row failed to start, and when the first did.

    Skipped and unfinished runs, failed retries and failed Run now requests are passed over.
    Any run that started ends the count, even if its turn failed later.
    """
    failures, first_failed_at = 0, 0
    newest = _newest_run(task.workspace_id, task.id, limit=_FAILED_STARTS_READ_LIMIT)
    for run in session.execute(newest.add_columns(SqlScheduledTaskRun.prompt_dispatch)):
        # A sandbox run saves its prompt before the sandbox starts, so the code decides too.
        started_then_failed = (
            run.status == _FAILED
            and run.prompt_dispatch == _DISPATCHED
            and run.error_code not in _FAILED_START_CODES
        )
        if run.status in _STARTED_RUN_STATUSES or started_then_failed:
            break
        if run.status == _FAILED and run.trigger_kind == _SCHEDULE_KIND:
            failures, first_failed_at = failures + 1, run.finished_at or run.scheduled_at
    return failures, first_failed_at


def _purge_finished_deleted_task(
    session: Session, task: SqlScheduledTask | None, run: SqlScheduledTaskRun
) -> None:
    """Remove retained records after completion; the caller holds the task lock."""
    if (
        task is None
        or task.state != encode_scheduled_task_state("deleted")
        or run.trigger_key is None
    ):
        return
    if run.status not in {
        encode_scheduled_task_run_status(status) for status in ("succeeded", "failed", "skipped")
    }:
        return
    session.delete(run)
    remaining = session.scalar(
        select(SqlScheduledTaskRun.id)
        .where(
            SqlScheduledTaskRun.workspace_id == task.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
            SqlScheduledTaskRun.id != run.id,
        )
        .limit(1)
        .with_for_update()
    )
    if remaining is None:
        session.delete(task)


# A hand-back, or an identity deferral of the firing that followed one.
_HANDED_BACK_ERROR_CODES = frozenset({"timer_host_moved", "owner_identity_unavailable_after_move"})


def _clear_timer_history(session: Session, task: SqlScheduledTask) -> bool | None:
    """Delete a timer's finished runs before it claims another firing; the caller holds its lock.

    A timer runs one firing at a time, so this finds at most one run; reading through the
    task-history index with a limit keeps the cleanup bounded regardless. Returns None,
    deleting nothing, while an earlier firing is unfinished; otherwise whether the newest
    run was handed back to another route.
    """
    runs = session.execute(
        select(SqlScheduledTaskRun.id, SqlScheduledTaskRun.status, SqlScheduledTaskRun.error_code)
        .where(
            SqlScheduledTaskRun.workspace_id == task.workspace_id,
            SqlScheduledTaskRun.scheduled_task_id == task.id,
        )
        .order_by(SqlScheduledTaskRun.scheduled_at.desc(), SqlScheduledTaskRun.id.desc())
        .limit(_TIMER_HISTORY_READ_LIMIT)
    ).all()
    if any(run.status not in _FINISHED_RUN_STATUSES for run in runs):
        return None
    if runs:
        session.execute(
            delete(SqlScheduledTaskRun).where(
                SqlScheduledTaskRun.workspace_id == task.workspace_id,
                SqlScheduledTaskRun.id.in_([run.id for run in runs]),
            )
        )
    return bool(runs) and runs[0].error_code in _HANDED_BACK_ERROR_CODES


_DEFAULT_TIMEZONE_KEY = "scheduled_task_default_timezone"


def _decode_timezone(raw: bytes | str | memoryview | None) -> str | None:
    """Return a stored zone only if it still names a valid IANA timezone."""
    if raw is None:
        return None
    try:
        timezone = json.loads(decode(raw, max_decoded_bytes=1024) or "null")
        if not isinstance(timezone, str):
            return None
        ZoneInfo(timezone)
    except (ValueError, KeyError, OSError, zstandard.ZstdError):
        return None
    return timezone


def _to_entity(row: SqlScheduledTask) -> ScheduledTask:
    """
    Convert a :class:`SqlScheduledTask` ORM row to a :class:`ScheduledTask`.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`ScheduledTask` dataclass instance.
    """
    return ScheduledTask(
        id=row.id,
        name=row.name,
        # The stored prompt carries an event trigger as its first line.
        prompt=split_event_trigger(row.prompt)[1],
        trigger_config=split_event_trigger(row.prompt)[0],
        user_id=row.user_id,
        account_generation=row.account_generation,
        agent_id=row.agent_id,
        timezone=row.timezone,
        created_at=row.created_at,
        workspace_id=row.workspace_id or DEFAULT_WORKSPACE_ID,
        rrule=row.rrule,
        model_override=row.model_override,
        reasoning_effort=row.reasoning_effort,
        permission_mode=row.permission_mode,
        mcp_services=decode_mcp_services(row.mcp_services),
        max_cost_usd=row.max_cost_usd,
        policies=decode_task_policies(row.policies),
        notifications=row.notifications,
        max_retries=row.max_retries,
        overlap_mode=decode_scheduled_task_overlap_mode(row.overlap_mode),
        session_mode=decode_scheduled_task_session_mode(row.session_mode),
        kind=decode_scheduled_task_kind(row.kind),
        session_id=row.session_id,
        source_session_id=row.source_session_id,
        workflow_id=row.workflow_id,
        workspace=row.workspace,
        base_branch=row.base_branch,
        execution_target=decode_scheduled_task_execution_target(row.execution_target),
        host_id=row.host_id,
        state=decode_scheduled_task_state(row.state),
        last_run_at=row.last_run_at,
        last_run_conversation_id=row.last_run_conversation_id,
        updated_at=row.updated_at,
        next_run_at=row.next_run_at,
        project_id=row.project_id,
        delegation_ref=row.delegation_ref,
        owner_team=row.owner_team,
    )


# What a session is created with and keeps, so an edit to any of them makes a
# first run's session stale. updated_at has second resolution, so it alone
# would miss an edit in the same second.
_SESSION_CREATION_FIELDS = (
    "agent_id",
    "host_id",
    "workspace",
    "base_branch",
    "execution_target",
    "model_override",
    "reasoning_effort",
    "permission_mode",
    "mcp_services",
    "notifications",
    "project_id",
    "updated_at",
)


def _run_to_entity(row: SqlScheduledTaskRun) -> ScheduledTaskRun:
    """
    Convert a :class:`SqlScheduledTaskRun` ORM row to a :class:`ScheduledTaskRun`.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`ScheduledTaskRun` dataclass instance.
    """
    return ScheduledTaskRun(
        id=row.id,
        scheduled_task_id=row.scheduled_task_id,
        status=decode_scheduled_task_run_status(row.status),
        scheduled_at=row.scheduled_at,
        conversation_id=row.conversation_id,
        fired_at=row.fired_at,
        finished_at=row.finished_at,
        error=row.error,
        error_code=row.error_code,
        workspace_id=row.workspace_id,
        trigger_key=row.trigger_key,
        host_id=row.host_id,
        lease_expires_at=row.lease_expires_at,
        prompt_dispatch=None
        if row.prompt_dispatch is None
        else decode_scheduled_task_run_prompt_dispatch(row.prompt_dispatch),
    )


class SqlAlchemyScheduledTaskStore(ScheduledTaskStore):
    """
    SQLAlchemy-backed implementation of :class:`ScheduledTaskStore`.

    Persists scheduled tasks and their run history in a relational database via
    the SQLAlchemy ORM.
    """

    # Keyset page size for the scheduler-boot full scan. An instance attribute
    # so tests can shrink it to exercise multi-page pagination cheaply.
    _active_boot_batch_size = 10_000
    _cleanup_batch_size = 100
    # Each purge page holds the deleted task's row lock, which in-flight runs of that
    # task need to finish; a small page keeps those waits short.
    _deleted_task_purge_batch_size = 20

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """
        Initialize the SQLAlchemy scheduled-task store.

        Creates or reuses a SQLAlchemy engine and session factory for the
        given database URI.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///chat.db"``.
        """
        super().__init__(storage_location)
        self._dispatch_enabled = False
        self._trigger_poll_seconds: int | Callable[[ScheduledTask], int] | None = None
        # Where each event task's history pruning carries on; see _prune_event_runs.
        self._prune_lock = threading.Lock()
        self._prune_cursors: LRUCache[tuple[int, str], tuple[int, str]] = LRUCache(
            maxsize=_PRUNE_CURSOR_TASKS
        )
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.scheduled_task_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.scheduled_task_store",
            reuse_shared_reads=False,
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.scheduled_task_store",
            immediate=True,
        )

    # ── Scheduled tasks ──────────────────────────────────────────

    def create(
        self,
        scheduled_task_id: str,
        name: str,
        prompt: str,
        rrule: str,
        user_id: str | None,
        agent_id: str,
        timezone: str,
        *,
        model_override: str | None = None,
        reasoning_effort: str | None = None,
        permission_mode: str | None = None,
        mcp_services: tuple[str, ...] = (),
        max_cost_usd: float | None = None,
        policies: tuple[ScheduledTaskPolicy, ...] = (),
        notifications: bool = True,
        max_retries: int = 0,
        overlap_mode: str = "allow",
        session_mode: str = "new",
        session_id: str | None = None,
        source_session_id: str | None = None,
        workflow_id: str | None = None,
        workspace: str | None = None,
        base_branch: str | None = None,
        host_id: str | None = None,
        project_id: str | None = None,
        execution_target: str = "connected_host",
        state: str = "active",
        delegation_ref: str | None = None,
        first_run_at: int | None = None,
        kind: str = "automation",
        schedule_anchor: int | None = None,
        trigger_config: dict[str, Any] | None = None,
        owner_team: str | None = None,
    ) -> ScheduledTask:
        """Insert a new scheduled task with a required recurring ``rrule``.

        A task with a ``trigger_config`` runs on events; its ``rrule`` is for servers
        that cannot read the trigger.
        """
        trigger_config = _bounded_trigger_config(trigger_config)
        encoded_kind = encode_scheduled_task_kind(kind)
        if kind == "reminder" and not fits_reminder(
            ScheduledTask(
                id=scheduled_task_id,
                name=name,
                prompt=prompt,
                rrule=rrule,
                user_id=user_id,
                agent_id=agent_id,
                timezone=timezone,
                created_at=0,
                session_mode=session_mode,
                session_id=session_id,
            )
        ):
            raise ValueError("a reminder needs a one-time rule that continues a given session")
        if kind == "timer" and (
            session_mode != "continue" or session_id is None or first_run_at is None
        ):
            raise ValueError("a timer needs the session it wakes and its first run time")
        now = now_epoch()
        created_at = now if schedule_anchor is None else schedule_anchor

        def write(session: Session) -> ScheduledTask:
            generation = require_active_account(session, user_id)
            if host_id is not None:
                require_room_for_pinned_task(session, host_id)
            row = SqlScheduledTask(
                account_generation=generation,
                id=scheduled_task_id,
                name=name,
                prompt=_joined_prompt(trigger_config, prompt),
                rrule=rrule,
                user_id=user_id,
                owner_team=owner_team,
                agent_id=agent_id,
                timezone=timezone,
                model_override=model_override,
                reasoning_effort=reasoning_effort,
                permission_mode=permission_mode,
                mcp_services=encode_mcp_services(mcp_services),
                max_cost_usd=max_cost_usd,
                policies=encode_task_policies(policies),
                notifications=notifications,
                max_retries=max_retries,
                overlap_mode=encode_scheduled_task_overlap_mode(overlap_mode),
                session_mode=encode_scheduled_task_session_mode(session_mode),
                kind=encoded_kind,
                session_id=session_id,
                source_session_id=source_session_id,
                workflow_id=workflow_id,
                workspace=workspace,
                base_branch=base_branch,
                execution_target=encode_scheduled_task_execution_target(execution_target),
                host_id=host_id,
                project_id=project_id,
                delegation_ref=delegation_ref,
                state=encode_scheduled_task_state(state),
                last_run_at=None,
                last_run_conversation_id=None,
                created_at=created_at,
                updated_at=None,
            )
            if kind == "timer":
                # The timer route picked the first run from its own clock; deriving it
                # again here could skip a firing that came due during the write.
                row.next_run_at = first_run_at
            else:
                self._refresh_schedule(row, now)
                if first_run_at is not None and row.next_run_at != first_run_at:
                    # Checked against the real creation time, so a request that arrives
                    # after the intended run cannot be saved for a later occurrence.
                    raise ScheduledTaskFirstRunMismatchError(first_run_at, row.next_run_at)
            session.add(row)
            session.flush()
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_task", write)

    def get(self, scheduled_task_id: str) -> ScheduledTask | None:
        """Return a scheduled task by id, or ``None`` if not found."""
        with self._session("select_task_by_id") as session:
            row = session.get(SqlScheduledTask, (current_workspace_id(), scheduled_task_id))
            if row is None:
                return None
            return _to_entity(row)

    def get_many(self, scheduled_task_ids: builtins.list[str]) -> dict[str, ScheduledTask]:
        """Return the tasks with these ids by primary key, in one read. See base class."""
        if not scheduled_task_ids:
            return {}
        with self._session("select_tasks_by_ids") as session:
            rows = session.scalars(
                select(SqlScheduledTask).where(
                    SqlScheduledTask.workspace_id == current_workspace_id(),
                    SqlScheduledTask.id.in_(sorted(set(scheduled_task_ids))),
                )
            ).all()
            return {row.id: _to_entity(row) for row in rows}

    def list(
        self,
        *,
        owner_user_id: str | None = None,
        exclude_agent_ids: frozenset[str] = frozenset(),
        kinds: Collection[str] | None = None,
    ) -> list[ScheduledTask]:
        """List non-deleted scheduled tasks ordered by ``created_at ASC, id ASC``.

        When *owner_user_id* is given, only tasks owned by that user are returned.
        Tasks bound to *exclude_agent_ids* are left out, and only *kinds* are read
        when given, so listing automations never loads an agent's timers.
        """
        with self._session("list_tasks") as session:
            stmt = (
                select(SqlScheduledTask)
                .with_hint(SqlScheduledTask, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                .where(SqlScheduledTask.workspace_id == current_workspace_id())
                .where(SqlScheduledTask.state != encode_scheduled_task_state("deleted"))
                .order_by(asc(SqlScheduledTask.created_at), asc(SqlScheduledTask.id))
            )
            if owner_user_id is not None:
                # A team's task is no person's, its creator's included.
                stmt = stmt.where(
                    SqlScheduledTask.user_id == owner_user_id,
                    SqlScheduledTask.owner_team.is_(None),
                ).with_hint(
                    SqlScheduledTask,
                    "FORCE INDEX (ix_scheduled_tasks_user_scope)",
                    dialect_name="mysql",
                )
            if exclude_agent_ids:
                stmt = stmt.where(SqlScheduledTask.agent_id.not_in(sorted(exclude_agent_ids)))
            if kinds is not None:
                stmt = stmt.where(
                    SqlScheduledTask.kind.in_(
                        sorted(encode_scheduled_task_kind(kind) for kind in kinds)
                    )
                )
            rows = session.execute(stmt).scalars().all()
            return [_to_entity(r) for r in rows]

    def list_owner_page(
        self,
        owner_user_id: str | None,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 100,
        kinds: Collection[str] | None = None,
    ) -> tuple[builtins.list[ScheduledTask], tuple[int, str] | None, int]:
        """Page physical owner candidates, charging deleted rows to the scan budget."""
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        stmt = select(SqlScheduledTask).where(
            SqlScheduledTask.workspace_id == current_workspace_id(),
            SqlScheduledTask.user_id == owner_user_id,
        )
        if kinds is not None:
            stmt = stmt.where(
                SqlScheduledTask.kind.in_(
                    sorted(encode_scheduled_task_kind(kind) for kind in kinds)
                )
            )
        if after is not None:
            stmt = stmt.where(
                self._cursor_after((SqlScheduledTask.created_at, SqlScheduledTask.id), after)
            )
        order = (SqlScheduledTask.created_at, SqlScheduledTask.id)
        if owner_user_id is None and self._engine.dialect.name != "mysql":
            # Only MySQL serves the key order under ``IS NULL`` without the null column.
            order = (SqlScheduledTask.user_id, *order)
        stmt = stmt.order_by(*order).limit(limit)
        with self._session("list_owner_tasks_page") as session:
            rows = session.execute(stmt).scalars().all()
        cursor = (rows[-1].created_at, rows[-1].id) if len(rows) == limit else None
        deleted = encode_scheduled_task_state("deleted")
        # A team's task is no person's: filtered after paging, like deleted rows.
        owned = [row for row in rows if row.state != deleted and row.owner_team is None]
        return [_to_entity(row) for row in owned], cursor, len(rows)

    def list_for_agent(
        self, agent_id: str, *, after: str | None = None, limit: int = 100
    ) -> tuple[builtins.list[ScheduledTask], str | None]:
        """See base class. Seeks ``ix_scheduled_tasks_agent``."""
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        stmt = select(SqlScheduledTask).where(
            SqlScheduledTask.workspace_id == current_workspace_id(),
            SqlScheduledTask.agent_id == agent_id,
        )
        if after is not None:
            stmt = stmt.where(SqlScheduledTask.id > after)
        stmt = (
            stmt.order_by(asc(SqlScheduledTask.id))
            .limit(limit + 1)
            # The primary key also walks the workspace by id, past other agents' tasks.
            .with_hint(SqlScheduledTask, "FORCE INDEX (ix_scheduled_tasks_agent)", "mysql")
        )
        with self._session("list_tasks_for_agent") as session:
            rows = session.execute(stmt).scalars().all()
        page = rows[:limit]
        cursor = page[-1].id if len(rows) > limit else None
        deleted = encode_scheduled_task_state("deleted")
        # Deleted tasks are dropped after paging so each query examines at most limit + 1 rows.
        return [_to_entity(row) for row in page if row.state != deleted], cursor

    def list_active_all_workspaces(self) -> builtins.list[ScheduledTask]:
        """List active scheduled tasks across every workspace for scheduler boot.

        Keyset-pages ``ix_scheduled_tasks_due``: tasks with no saved next run by
        ``(workspace_id, id)``, then the rest by ``(next_run_at, workspace_id, id)``,
        so each batch reads O(batch) index entries and every active task is armed.
        A task whose next run moves forward mid-scan can be read twice; the last
        read wins.
        """
        batch_size = self._active_boot_batch_size
        active = SqlScheduledTask.state == encode_scheduled_task_state("active")
        task_key = (SqlScheduledTask.workspace_id, SqlScheduledTask.id)
        # Only MySQL serves the key order under ``IS NULL`` without the null column.
        unscheduled_order = (
            task_key
            if self._engine.dialect.name == "mysql"
            else (SqlScheduledTask.next_run_at, *task_key)
        )
        scheduled_key = (SqlScheduledTask.next_run_at, *task_key)
        walks = (
            (SqlScheduledTask.next_run_at.is_(None), task_key, unscheduled_order),
            (SqlScheduledTask.next_run_at.is_not(None), scheduled_key, scheduled_key),
        )
        tasks: dict[tuple[int, str], ScheduledTask] = {}
        with self._session("list_active_tasks_for_all_workspaces") as session:
            for scope, cursor_columns, order in walks:
                cursor: tuple[Any, ...] | None = None
                while True:
                    stmt = (
                        select(SqlScheduledTask)
                        .with_hint(
                            SqlScheduledTask,
                            "FORCE INDEX (ix_scheduled_tasks_due)",
                            dialect_name="mysql",
                        )
                        .where(active, scope)
                    )
                    if cursor is not None:
                        stmt = stmt.where(self._cursor_after(cursor_columns, cursor))
                    # Refresh rows read on an earlier page, so a moved task's cursor is current.
                    stmt = stmt.order_by(*order).limit(batch_size)
                    rows = session.scalars(stmt.execution_options(populate_existing=True)).all()
                    for row in rows:
                        tasks[(row.workspace_id, row.id)] = _to_entity(row)
                    if len(rows) < batch_size:
                        break
                    cursor = tuple(getattr(rows[-1], column.key) for column in cursor_columns)
        return list(tasks.values())

    def update(
        self,
        scheduled_task_id: str,
        *,
        name: str | None = None,
        prompt: str | None = None,
        rrule: str | None = None,
        agent_id: str | None = None,
        timezone: str | None = None,
        model_override: str | None = _UNSET,
        reasoning_effort: str | None = _UNSET,
        permission_mode: str | None = _UNSET,
        mcp_services: tuple[str, ...] | None = None,
        max_cost_usd: float | None = _UNSET,
        policies: tuple[ScheduledTaskPolicy, ...] | None = None,
        notifications: bool | None = None,
        max_retries: int | None = None,
        overlap_mode: str | None = None,
        session_mode: str | None = None,
        session_id: str | None = _UNSET,
        workflow_id: str | None = _UNSET,
        workspace: str | None = _UNSET,
        base_branch: str | None = _UNSET,
        host_id: str | None = _UNSET,
        project_id: str | None = _UNSET,
        execution_target: str | None = None,
        state: str | None = None,
        last_run_at: int | None = None,
        last_run_conversation_id: str | None = _UNSET,
        trigger_config: dict[str, Any] | None = _UNSET,
        expected_schedule: ScheduledTask | None = None,
        guard: Callable[[ScheduledTask], None] | None = None,
    ) -> ScheduledTask | None:
        """Update mutable fields.

        ``None`` leaves most fields unchanged. For the per-task overrides
        (``model_override``, ``reasoning_effort``, ``permission_mode``),
        ``workspace``, ``base_branch``, ``host_id``, ``project_id``, ``max_cost_usd``,
        ``session_id``, ``workflow_id``, and ``last_run_conversation_id``, the
        sentinel default means "not provided / leave unchanged"; passing ``None``
        explicitly sets the column to NULL —
        so resetting an override to the agent default actually clears it (a set
        ``bypassPermissions`` can be turned back off), and clearing both
        ``host_id`` and ``workspace`` unpins a task (e.g. switching it to
        managed-sandbox execution). Passing ``rrule`` updates the recurring
        trigger and ``agent_id`` rebinds the task to a different agent
        (switching the harness future firings run); ``None`` leaves either
        unchanged. ``trigger_config`` sets or, with ``None``, removes the event trigger.
        ``guard`` runs on the locked row before any write; see the base class.
        """
        if trigger_config is not _UNSET:
            trigger_config = _bounded_trigger_config(trigger_config)
        updated_at = now_epoch()
        checks_owner = state is not None and state != "deleted"

        def check_unchanged(row: SqlScheduledTask) -> None:
            """Raise if the caller's guard or schedule snapshot rejects the locked task."""
            if guard is not None:
                guard(_to_entity(row))
            if expected_schedule is not None:
                current = _to_entity(row)
                if any(
                    getattr(current, field) != getattr(expected_schedule, field)
                    # The agent and MCP services are validated together, so an
                    # edit to either since the snapshot invalidates the other.
                    for field in (
                        "rrule",
                        "session_mode",
                        "execution_target",
                        "agent_id",
                        "mcp_services",
                        "trigger_config",
                        "permission_mode",
                    )
                ):
                    raise OmnigentError(
                        "The automation's schedule, execution, agent or MCP settings changed. "
                        "Reload and try again.",
                        code=ErrorCode.CONFLICT,
                    )

        def write(session: Session) -> ScheduledTask | None:
            # Writers lock accounts before resource rows, so the owner read without a
            # lock is checked first; the recheck below catches a change before the lock.
            checked_owner = None
            if checks_owner:
                checked_owner = session.execute(
                    select(SqlScheduledTask.user_id, SqlScheduledTask.account_generation).where(
                        SqlScheduledTask.workspace_id == current_workspace_id(),
                        SqlScheduledTask.id == scheduled_task_id,
                        SqlScheduledTask.state != encode_scheduled_task_state("deleted"),
                    )
                ).one_or_none()
                if checked_owner is not None:
                    require_active_account(
                        session, checked_owner.user_id, generation=checked_owner.account_generation
                    )
            row = session.get(
                SqlScheduledTask, (current_workspace_id(), scheduled_task_id), with_for_update=True
            )
            if row is None or row.state == encode_scheduled_task_state("deleted"):
                return None
            check_unchanged(row)
            if checks_owner and (
                checked_owner is None
                or tuple(checked_owner) != (row.user_id, row.account_generation)
            ):
                require_active_account(session, row.user_id, generation=row.account_generation)
            schedule_before = (row.rrule, row.timezone, row.state)
            overlap_before = row.overlap_mode
            trigger_before = is_trigger_automation(_to_entity(row))
            changed = False
            if name is not None and row.name != name:
                row.name = name
                changed = True
            stored_trigger, stored_prompt = split_event_trigger(row.prompt)
            joined = _joined_prompt(
                stored_trigger if trigger_config is _UNSET else trigger_config,
                stored_prompt if prompt is None else prompt,
            )
            if row.prompt != joined:
                row.prompt = joined
                changed = True
            if rrule is not None and row.rrule != rrule:
                row.rrule = rrule
                changed = True
            if agent_id is not None and row.agent_id != agent_id:
                row.agent_id = agent_id
                changed = True
            if timezone is not None and row.timezone != timezone:
                row.timezone = timezone
                changed = True
            if model_override is not _UNSET and row.model_override != model_override:
                row.model_override = model_override
                changed = True
            if reasoning_effort is not _UNSET and row.reasoning_effort != reasoning_effort:
                row.reasoning_effort = reasoning_effort
                changed = True
            if permission_mode is not _UNSET and row.permission_mode != permission_mode:
                row.permission_mode = permission_mode
                changed = True
            if mcp_services is not None:
                encoded_services = encode_mcp_services(mcp_services)
                if row.mcp_services != encoded_services:
                    row.mcp_services = encoded_services
                    changed = True
            if max_cost_usd is not _UNSET and row.max_cost_usd != max_cost_usd:
                row.max_cost_usd = max_cost_usd
                changed = True
            if policies is not None:
                encoded_policies = encode_task_policies(policies)
                if row.policies != encoded_policies:
                    row.policies = encoded_policies
                    changed = True
            if notifications is not None and row.notifications != notifications:
                row.notifications = notifications
                changed = True
            if max_retries is not None and row.max_retries != max_retries:
                row.max_retries = max_retries
                changed = True
            if overlap_mode is not None:
                encoded_overlap = encode_scheduled_task_overlap_mode(overlap_mode)
                if row.overlap_mode != encoded_overlap:
                    row.overlap_mode = encoded_overlap
                    changed = True
            if session_mode is not None:
                encoded_mode = encode_scheduled_task_session_mode(session_mode)
                if row.session_mode != encoded_mode:
                    row.session_mode = encoded_mode
                    changed = True
            if session_id is not _UNSET and row.session_id != session_id:
                row.session_id = session_id
                changed = True
            if workflow_id is not _UNSET and row.workflow_id != workflow_id:
                row.workflow_id = workflow_id
                changed = True
            if workspace is not _UNSET and row.workspace != workspace:
                row.workspace = workspace
                changed = True
            if base_branch is not _UNSET and row.base_branch != base_branch:
                row.base_branch = base_branch
                changed = True
            if host_id is not _UNSET and row.host_id != host_id:
                if host_id is not None:
                    # The task isn't pinned there yet, so the count leaves it out.
                    require_room_for_pinned_task(session, host_id)
                row.host_id = host_id
                changed = True
            if project_id is not _UNSET and row.project_id != project_id:
                row.project_id = project_id
                changed = True
            if execution_target is not None:
                encoded_target = encode_scheduled_task_execution_target(execution_target)
                if row.execution_target != encoded_target:
                    row.execution_target = encoded_target
                    changed = True
            if state is not None:
                encoded_state = encode_scheduled_task_state(state)
                if row.state != encoded_state:
                    row.state = encoded_state
                    changed = True
            if last_run_at is not None and row.last_run_at != last_run_at:
                row.last_run_at = last_run_at
                changed = True
            if last_run_conversation_id is not _UNSET and (
                row.last_run_conversation_id != last_run_conversation_id
            ):
                row.last_run_conversation_id = last_run_conversation_id
                changed = True
            if row.kind == encode_scheduled_task_kind("reminder") and not fits_reminder(
                _to_entity(row)
            ):
                # An edit that makes it recur or leave its session makes it an automation.
                row.kind = encode_scheduled_task_kind("automation")
                changed = True
            # Becoming or ceasing to be a trigger changes who picks the next poll.
            trigger_changed = (
                self._trigger_poll_seconds is not None
                and is_trigger_automation(_to_entity(row)) != trigger_before
            )
            if (row.rrule, row.timezone, row.state) != schedule_before or trigger_changed:
                self._refresh_schedule(row, updated_at)
            if (state is not None or max_retries is not None) and row.state != (
                encode_scheduled_task_state("deleted")
            ):
                _drop_ruled_out_retry(session, row, updated_at)
            if state is not None and row.state == encode_scheduled_task_state("paused"):
                _drop_queued_run(session, row, updated_at, "task_paused")
                if schedule_before[2] != row.state and not _skip_waiting_requests(
                    session, row, updated_at, self._cleanup_batch_size
                ):
                    raise _RequestsStillWaiting
            elif overlap_before != _SKIP_MODE and row.overlap_mode == _SKIP_MODE:
                # As ``skip`` would have recorded it when it came due behind the previous run.
                # One queued under ``queue`` still waits if the task went through ``allow``.
                _drop_queued_run(session, row, updated_at, "previous_run_active")
            if changed:
                row.updated_at = updated_at
            session.flush()
            return _to_entity(row)

        if state != "paused":
            return run_write_transaction(self._session_immediate, "update_task", write)

        def still_pausing(row: SqlScheduledTask) -> bool:
            if row.state in _UNPAUSABLE_STATES:
                return False
            # A pause the write would reject cancels nothing.
            check_unchanged(row)
            return True

        return self._pause(
            scheduled_task_id, still_pausing, write, "update_task", check_owner=True
        )

    def _pause(
        self,
        scheduled_task_id: str,
        still_pausing: Callable[[SqlScheduledTask], bool],
        write: Callable[[Session], _T],
        operation: str,
        *,
        check_owner: bool,
    ) -> _T:
        """Run the pausing *write*, first skipping waiting Run now requests if it must.

        *write* is retried after it finds over a page waiting; the writes in between
        skip a page each while *still_pausing* holds for the locked task.
        """

        def cancel_page(session: Session) -> bool:
            if check_owner:
                # As the pausing write does: the owner before the task row.
                owner = session.execute(
                    select(SqlScheduledTask.user_id, SqlScheduledTask.account_generation).where(
                        SqlScheduledTask.workspace_id == current_workspace_id(),
                        SqlScheduledTask.id == scheduled_task_id,
                        SqlScheduledTask.state != encode_scheduled_task_state("deleted"),
                    )
                ).one_or_none()
                if owner is not None:
                    require_active_account(
                        session, owner.user_id, generation=owner.account_generation
                    )
            row = session.get(
                SqlScheduledTask, (current_workspace_id(), scheduled_task_id), with_for_update=True
            )
            if row is None or not still_pausing(row):
                return True
            return _skip_waiting_requests(session, row, now_epoch(), self._cleanup_batch_size)

        page_writes = 0
        for attempt in range(_PAUSE_ATTEMPTS):
            # After a try that found over a page waiting, skip them a page per write first.
            while attempt and not run_write_transaction(
                self._session_immediate, "cancel_run_now_requests_before_pause", cancel_page
            ):
                page_writes += 1
                if page_writes >= _PAUSE_PAGE_WRITES:
                    raise OmnigentError(_PAUSE_UNFINISHED, code=ErrorCode.CONFLICT)
            try:
                return run_write_transaction(self._session_immediate, operation, write)
            except _RequestsStillWaiting:
                continue
        raise OmnigentError(_PAUSE_UNFINISHED, code=ErrorCode.CONFLICT)

    def clear_project_id(self, scheduled_task_id: str, project_id: str) -> bool:
        """Clear the task's project only while it is still *project_id*."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlScheduledTask)
                    .where(
                        SqlScheduledTask.workspace_id == current_workspace_id(),
                        SqlScheduledTask.id == scheduled_task_id,
                        SqlScheduledTask.project_id == project_id,
                    )
                    .values(project_id=None, updated_at=now_epoch())
                ),
            )
            return result.rowcount > 0

        return run_write_transaction(self._session_immediate, "clear_task_project", write)

    def adopt_session(
        self,
        scheduled_task_id: str,
        session_id: str,
        *,
        snapshot: ScheduledTask,
        host_id: str | None = None,
    ) -> AdoptOutcome:
        """Record the first firing's session under the task lock, unless the task changed."""

        def write(session: Session) -> AdoptOutcome:
            row = session.get(
                SqlScheduledTask, (current_workspace_id(), scheduled_task_id), with_for_update=True
            )
            if (
                row is None
                or row.state == encode_scheduled_task_state("deleted")
                or row.session_mode != encode_scheduled_task_session_mode("continue")
            ):
                return "stale"
            if row.session_id is not None:
                return "taken"
            current = _to_entity(row)
            if any(
                getattr(current, name) != getattr(snapshot, name)
                for name in _SESSION_CREATION_FIELDS
            ):
                return "stale"
            row.session_id = session_id
            if host_id is not None and row.host_id is None:
                row.host_id = host_id
            row.updated_at = now_epoch()
            return "adopted"

        return run_write_transaction(self._session_immediate, "adopt_task_session", write)

    def release_session(self, scheduled_task_id: str, session_id: str) -> bool:
        """Clear the task's session under the task lock, only if it is still *session_id*."""

        def write(session: Session) -> bool:
            row = session.get(
                SqlScheduledTask, (current_workspace_id(), scheduled_task_id), with_for_update=True
            )
            if (
                row is None
                or row.state == encode_scheduled_task_state("deleted")
                or row.session_id != session_id
            ):
                return False
            row.session_id = None
            return True

        return run_write_transaction(self._session_immediate, "release_task_session", write)

    def delete(
        self,
        scheduled_task_id: str,
        *,
        guard: Callable[[ScheduledTask], None] | None = None,
        drain_history: bool = True,
    ) -> bool:
        """Hide the task and purge history, optionally stopping after one bounded page."""

        def write(session: Session) -> bool:
            # Match admission and session deletion's host-before-task lock order.
            host_id = continued_sandbox_host_id(scheduled_task_id, current_workspace_id())
            host = session.get(SqlHost, (current_workspace_id(), host_id), with_for_update=True)
            retained = (
                session.get(
                    SqlPreference,
                    (current_workspace_id(), "__host_lifecycle__", "retained_sandbox:" + host_id),
                    with_for_update=True,
                )
                if host is not None
                else None
            )
            row = session.get(
                SqlScheduledTask, (current_workspace_id(), scheduled_task_id), with_for_update=True
            )
            removed = row is not None and row.state != encode_scheduled_task_state("deleted")
            if removed:
                assert row is not None
                if guard is not None:
                    guard(_to_entity(row))
                row.state = encode_scheduled_task_state("deleted")
                row.next_run_at = None
                row.updated_at = now_epoch()
            if host is not None and retained is not None and retained.value == scheduled_task_id:
                delete_unused_host_in_session(session, host)
            return removed

        removed = run_write_transaction(self._session_immediate, "delete_task", write)
        cursor = None
        try:
            while True:
                cursor, _ = self._purge_deleted_task_page(scheduled_task_id, after=cursor)
                if cursor is None or not drain_history:
                    break
        except Exception:
            # Deletion already committed; cleanup can be retried explicitly.
            # Automatic retries require an enabled persistent-scheduler sweep.
            _logger.exception("History cleanup deferred for deleted task %s", scheduled_task_id)
        return removed

    def _purge_deleted_task_page(
        self, task_id: str, *, after: tuple[int, str] | None = None, skip_locked: bool = False
    ) -> tuple[tuple[int, str] | None, bool]:
        """Return the next run cursor and whether this visit removed the task."""

        def write(session: Session) -> tuple[tuple[int, str] | None, bool]:
            # The background sweep skips a task another replica holds; an explicit delete waits.
            task = session.get(
                SqlScheduledTask,
                (current_workspace_id(), task_id),
                with_for_update={"skip_locked": True} if skip_locked else True,
            )
            if task is None or task.state != encode_scheduled_task_state("deleted"):
                return None, False
            columns = (SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.id)
            stmt = (
                select(SqlScheduledTaskRun)
                .where(
                    SqlScheduledTaskRun.workspace_id == current_workspace_id(),
                    SqlScheduledTaskRun.scheduled_task_id == task_id,
                )
                .order_by(*columns)
                .limit(self._deleted_task_purge_batch_size)
                .with_for_update()
            )
            if after is not None:
                stmt = stmt.where(self._cursor_after(columns, after))
            runs = list(session.scalars(stmt))
            if not runs:
                remaining = session.scalar(
                    select(SqlScheduledTaskRun.id)
                    .where(
                        SqlScheduledTaskRun.workspace_id == current_workspace_id(),
                        SqlScheduledTaskRun.scheduled_task_id == task_id,
                    )
                    .limit(1)
                )
                if remaining is None:
                    session.delete(task)
                return None, remaining is None
            cursor = (runs[-1].scheduled_at, runs[-1].id)
            timestamp = now_epoch()
            stale_before = timestamp - STALE_RUN_MAX_AGE_SECONDS
            for run in runs:
                age_from = run.fired_at if run.fired_at is not None else run.scheduled_at
                stale_running = (
                    run.status == encode_scheduled_task_run_status("running")
                    and age_from <= stale_before
                )
                if run.trigger_key is not None and stale_running:
                    # Apply the read-time backstop under the row lock; the next
                    # sweep removes the failed record like any other finished run.
                    _fail_stale_run(run, timestamp)
                elif run.trigger_key is None or run.status not in _UNFINISHED_CLAIM_STATUSES:
                    session.delete(run)
            return cursor, False

        return run_write_transaction(self._session_immediate, "purge_deleted_task_page", write)

    def purge_deleted_tasks(
        self,
        *,
        after: DeletedTaskCursor | None = None,
        limit: int = 100,
        on_purged: Callable[[ScheduledTask], None] | None = None,
    ) -> DeletedTaskCursor | None:
        """Retry one page of interrupted deletions; retain unfinished runs for recovery."""
        if limit < 1:
            raise ValueError("The deleted-task cleanup page size must be at least 1.")
        with self._session("discover_deleted_tasks") as session:
            columns = (SqlScheduledTask.workspace_id, SqlScheduledTask.id)
            stmt = (
                select(SqlScheduledTask)
                .where(
                    SqlScheduledTask.state == encode_scheduled_task_state("deleted"),
                    SqlScheduledTask.next_run_at.is_(None),
                )
                .order_by(
                    *(
                        columns
                        if self._engine.dialect.name == "mysql"
                        else (SqlScheduledTask.next_run_at, *columns)
                    )
                )
                .limit(limit)
            )
            if after is not None:
                task_key = after[:2]
                stmt = stmt.where(
                    self._cursor_after(columns, task_key, inclusive=after[2] is not None)
                )
            tasks = [_to_entity(row) for row in session.scalars(stmt)]
        for task in tasks:
            workspace_id, task_id = task.workspace_id, task.id
            try:
                with workspace_scope(workspace_id):
                    run_cursor = (
                        after[2]
                        if after is not None and after[:2] == (workspace_id, task_id)
                        else None
                    )
                    next_run_cursor, purged = self._purge_deleted_task_page(
                        task_id, after=run_cursor, skip_locked=True
                    )
                    if purged and on_purged is not None:
                        try:
                            on_purged(task)
                        except Exception:
                            # No retry: the provider's lifetime cap bounds orphaned sandboxes.
                            _logger.exception(
                                "Cleanup failed for purged task %s in workspace %s",
                                task_id,
                                workspace_id,
                            )
                if next_run_cursor is not None:
                    return (workspace_id, task_id, next_run_cursor)
            except Exception:
                _logger.exception(
                    "Could not clean up deleted task %s in workspace %s; "
                    "continuing with other tasks and retrying on the next scan",
                    task_id,
                    workspace_id,
                )
        return (tasks[-1].workspace_id, tasks[-1].id, None) if len(tasks) == limit else None

    def get_default_timezone(self, user_id: str | None) -> str | None:
        """Read the user's recorded zone; an invalid stored value reads as unset."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_default_timezone") as session:
            # Decode raw bytes here so a malformed value cannot fail in the ORM result processor.
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == _DEFAULT_TIMEZONE_KEY,
                )
            )
            return _decode_timezone(raw)

    def set_default_timezone(self, user_id: str | None, timezone: str) -> None:
        """Upsert the user's zone, skipping the write when it is unchanged."""
        if self.get_default_timezone(user_id) == timezone:
            return

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            upsert_preference_row(
                session,
                user_id=RESERVED_USER_LOCAL if user_id is None else user_id,
                key=_DEFAULT_TIMEZONE_KEY,
                value=json.dumps(timezone),
            )

        run_write_transaction(self._session_immediate, "save_default_timezone", write)

    # ── Runs ─────────────────────────────────────────────────────

    def create_run(
        self,
        run_id: str,
        scheduled_task_id: str,
        status: str,
        scheduled_at: int,
        *,
        conversation_id: str | None = None,
        fired_at: int | None = None,
        finished_at: int | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> ScheduledTaskRun:
        """Insert a new scheduled-task-run row."""

        def write(session: Session) -> ScheduledTaskRun:
            row = SqlScheduledTaskRun(
                id=run_id,
                scheduled_task_id=scheduled_task_id,
                status=encode_scheduled_task_run_status(status),
                scheduled_at=scheduled_at,
                conversation_id=conversation_id,
                fired_at=fired_at,
                finished_at=finished_at,
                error=error,
                error_code=error_code,
            )
            session.add(row)
            session.flush()
            return _run_to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_task_run", write)

    def list_inbox_failures(
        self,
        *,
        owner_user_id: str | None,
        generation: str | None = None,
        check_generation: bool = False,
        after: tuple[int, str] | None = None,
        limit: int = 50,
        exclude_agent_ids: frozenset[str] = frozenset(),
    ) -> tuple[builtins.list[AutomationFailure], tuple[int, str] | None]:
        """Bound discovery by the owner/task index, then batch indexed newest-run reads."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        with self._session("list_inbox_failures") as session:
            stmt = select(
                SqlScheduledTask.id,
                SqlScheduledTask.name,
                SqlScheduledTask.created_at,
                SqlScheduledTask.state,
                SqlScheduledTask.account_generation,
                SqlScheduledTask.user_id,
                SqlScheduledTask.kind,
                SqlScheduledTask.owner_team,
            ).where(
                SqlScheduledTask.workspace_id == current_workspace_id(),
                SqlScheduledTask.user_id == owner_user_id,
            )
            if exclude_agent_ids:
                stmt = stmt.where(SqlScheduledTask.agent_id.not_in(sorted(exclude_agent_ids)))
            if after is not None:
                stmt = stmt.where(
                    self._cursor_after(
                        (SqlScheduledTask.created_at, SqlScheduledTask.id), after, descending=True
                    )
                )
            tasks = session.execute(
                stmt.order_by(
                    SqlScheduledTask.created_at.desc(), SqlScheduledTask.id.desc()
                ).limit(limit + 1)
            ).all()
            page = tasks[:limit]
            cursor = (page[-1].created_at, page[-1].id) if len(tasks) > limit else None
            # Filter after paging to bound scans even through deleted/rotated owners
            # and timers, whose missed wakes belong to their sessions, not the Inbox.
            page = [
                task
                for task in page
                if task.user_id == owner_user_id
                and task.owner_team is None
                and task.kind != _TIMER_KIND
                and task.state != encode_scheduled_task_state("deleted")
                and (not check_generation or task.account_generation == generation)
            ]
            if not page:
                return [], cursor
            # The task-page cap bounds the UNION to 100 indexed one-row reads.
            newest_runs = {
                run.scheduled_task_id: run
                for run in session.execute(
                    union_all(
                        *(
                            select(_newest_run(current_workspace_id(), task.id).subquery())
                            for task in page
                        )
                    )
                )
            }
            failed_runs = []
            for task in page:
                run = newest_runs.get(task.id)
                if run is not None and _passes_over_newest(
                    run.status, run.trigger_kind, run.error_code
                ):
                    run = _latest_run(session, current_workspace_id(), task.id, newest=run)
                if run is not None and (
                    run.status == encode_scheduled_task_run_status("failed")
                    and (
                        run.conversation_id is None
                        or run.error_code in AGENT_REPORTED_ERROR_CODES.values()
                    )
                ):
                    failed_runs.append((task, run))
            # One primary-key read for the reasons, only when an agent reported a failure or
            # one paused its automation.
            reported_ids = [
                run.id
                for task, run in failed_runs
                if run.error_code in AGENT_REPORTED_ERROR_CODES.values()
                or (
                    task.state == encode_scheduled_task_state("paused")
                    and run.error_code in PAUSING_STARTUP_ERROR_CODES
                )
            ]
            reasons: dict[str, str | None] = {}
            if reported_ids:
                reasons = dict(
                    row
                    for row in session.execute(
                        select(SqlScheduledTaskRun.id, SqlScheduledTaskRun.error).where(
                            SqlScheduledTaskRun.workspace_id == current_workspace_id(),
                            SqlScheduledTaskRun.id.in_(reported_ids),
                        )
                    ).tuples()
                )
            failures = [
                AutomationFailure(
                    task_id=task.id,
                    task_name=task.name,
                    run_id=run.id,
                    scheduled_at=run.scheduled_at,
                    finished_at=run.finished_at,
                    error_code=run.error_code,
                    reason=reasons.get(run.id),
                )
                for task, run in failed_runs
            ]
            return failures, cursor

    def get_run(self, run_id: str) -> ScheduledTaskRun | None:
        """Read a run's durable outcome without scanning its task's history."""
        with self._session("select_task_run") as session:
            row = session.get(SqlScheduledTaskRun, (current_workspace_id(), run_id))
            return _run_to_entity(row) if row is not None else None

    def list_runs(
        self,
        scheduled_task_id: str,
        *,
        limit: int = 100,
        after_id: str | None = None,
        scheduled_through: int | None = None,
    ) -> tuple[builtins.list[ScheduledTaskRun], str | None]:
        """List a task's runs ordered by ``scheduled_at DESC, id DESC``.

        Cursor-paginated: fetches ``limit`` runs and returns
        ``(runs, next_cursor)`` where ``next_cursor`` is the id of the last
        returned run when a further page exists, else ``None``. Run ids are
        random UUIDs (not monotonic), so the keyset resolves the cursor row's
        ``scheduled_at`` and compares the full ``(scheduled_at, id)`` tuple —
        an id-only keyset would be incorrect under the compound DESC order.

        :param scheduled_task_id: The task whose runs to return.
        :param limit: Maximum number of runs per page.
        :param scheduled_through: Include only occurrences scheduled at or before
            this epoch. Uses the task/time index without scanning newer history.
        :param after_id: Return runs ordered after this run id (exclusive).
        :returns: ``(runs, next_cursor)``.
        """
        with self._session("list_task_runs") as session:
            stmt = (
                select(SqlScheduledTaskRun)
                .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
                .where(SqlScheduledTaskRun.scheduled_task_id == scheduled_task_id)
                .order_by(desc(SqlScheduledTaskRun.scheduled_at), desc(SqlScheduledTaskRun.id))
            )
            if scheduled_through is not None:
                stmt = stmt.where(SqlScheduledTaskRun.scheduled_at <= scheduled_through).with_hint(
                    SqlScheduledTaskRun,
                    "FORCE INDEX (ix_scheduled_task_runs_scheduled_task_id)",
                    "mysql",
                )
            if after_id is not None:
                cursor_scheduled_at = (
                    select(SqlScheduledTaskRun.scheduled_at)
                    .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
                    .where(SqlScheduledTaskRun.scheduled_task_id == scheduled_task_id)
                    .where(SqlScheduledTaskRun.id == after_id)
                    .scalar_subquery()
                )
                # DESC order: the next page holds rows whose (scheduled_at, id)
                # sorts strictly *after* the cursor, i.e. is strictly smaller.
                stmt = stmt.where(
                    or_(
                        SqlScheduledTaskRun.scheduled_at < cursor_scheduled_at,
                        and_(
                            SqlScheduledTaskRun.scheduled_at == cursor_scheduled_at,
                            SqlScheduledTaskRun.id < after_id,
                        ),
                    )
                )
            rows = session.execute(stmt.limit(limit + 1)).scalars().all()
            has_more = len(rows) > limit
            page = list(rows[:limit])
            next_cursor = page[-1].id if has_more else None
            return [_run_to_entity(r) for r in page], next_cursor

    def list_run_statuses(
        self,
        scheduled_task_id: str,
        *,
        since: int,
        until: int,
        limit: int,
    ) -> builtins.list[tuple[int, str]]:
        """Return the time and status of a task's newest runs scheduled in ``[since, until)``.

        Walks ``ix_scheduled_task_runs_scheduled_task_id`` back from *until* and
        stops at *limit* runs, so neither the range nor the task's history grows it.

        :param scheduled_task_id: The task whose runs to read.
        :param since: Epoch seconds the range starts at (inclusive).
        :param until: Epoch seconds the range ends at (exclusive).
        :param limit: The most runs to return.
        :returns: ``(scheduled_at, status)`` of up to *limit* runs, the ones
            scheduled latest in the range, newest first.
        """
        stmt = (
            select(SqlScheduledTaskRun.scheduled_at, SqlScheduledTaskRun.status)
            .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
            .where(SqlScheduledTaskRun.scheduled_task_id == scheduled_task_id)
            .where(SqlScheduledTaskRun.scheduled_at >= since)
            .where(SqlScheduledTaskRun.scheduled_at < until)
            .order_by(desc(SqlScheduledTaskRun.scheduled_at), desc(SqlScheduledTaskRun.id))
            .limit(limit)
            # ix_scheduled_task_runs_task_status holds both columns but can't seek
            # the range, so MySQL could choose it and read the task's whole history.
            .with_hint(
                SqlScheduledTaskRun,
                "FORCE INDEX (ix_scheduled_task_runs_scheduled_task_id)",
                "mysql",
            )
        )
        with self._session("list_task_run_statuses") as session:
            return [
                (scheduled_at, decode_scheduled_task_run_status(status))
                for scheduled_at, status in session.execute(stmt)
            ]

    def update_run(
        self,
        run_id: str,
        *,
        status: str,
        finished_at: int,
        error: str | None = None,
        error_code: str | None = None,
    ) -> ScheduledTaskRun | None:
        """Transition a still-``running`` run to a terminal status.

        Conditional on the current status being ``running`` so an
        already-terminal run is never clobbered and concurrent sweeps cannot
        double-transition (see the interface docstring).
        """
        running_code = encode_scheduled_task_run_status("running")

        def write(session: Session) -> ScheduledTaskRun | None:
            task_id = session.scalar(
                select(SqlScheduledTaskRun.scheduled_task_id).where(
                    SqlScheduledTaskRun.workspace_id == current_workspace_id(),
                    SqlScheduledTaskRun.id == run_id,
                )
            )
            if task_id is None:
                return None
            # Match deletion's lock order: task first, then its run.
            task = session.get(
                SqlScheduledTask, (current_workspace_id(), task_id), with_for_update=True
            )
            row = session.get(
                SqlScheduledTaskRun, (current_workspace_id(), run_id), with_for_update=True
            )
            if row is None or row.status != running_code:
                return None
            row.status = encode_scheduled_task_run_status(status)
            row.finished_at = finished_at
            row.error = error
            row.error_code = error_code
            result = _run_to_entity(row)
            _purge_finished_deleted_task(session, task, row)
            return result

        return run_write_transaction(self._session_immediate, "update_task_run", write)

    def has_active_run(self, scheduled_task_id: str, conversation_id: str) -> bool:
        """Whether the task has a ``starting`` or ``running`` run in a conversation."""
        active_codes = [
            encode_scheduled_task_run_status("starting"),
            encode_scheduled_task_run_status("running"),
        ]
        with self._session("select_active_run_by_conversation") as session:
            stmt = (
                select(SqlScheduledTaskRun.id)
                .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
                .where(SqlScheduledTaskRun.conversation_id == conversation_id)
                .where(SqlScheduledTaskRun.status.in_(active_codes))
                .where(SqlScheduledTaskRun.scheduled_task_id == scheduled_task_id)
                .limit(1)
            )
            return session.execute(stmt).first() is not None

    def has_unfinished_run(self, scheduled_task_id: str, *, running_since: int) -> bool:
        """Seek the task's ``starting``, ``running`` and requested runs; see the protocol."""
        workspace_id = current_workspace_id()
        with self._session("select_unfinished_task_run") as session:
            unfinished = _has_unfinished_run(
                session, workspace_id, scheduled_task_id, running_since
            )
        if unfinished is not None:
            return unfinished

        def write(session: Session) -> bool:
            task = session.get(
                SqlScheduledTask, (workspace_id, scheduled_task_id), with_for_update=True
            )
            if task is not None:
                _fail_stale_runs(session, task, running_since)
            # Still unknown past this page: unfinished for now, and the next check goes on.
            return (
                _has_unfinished_run(session, workspace_id, scheduled_task_id, running_since)
                is not False
            )

        return run_write_transaction(self._session_immediate, "fail_stale_task_runs", write)

    def list_failed_runs(
        self, scheduled_task_id: str, *, limit: int
    ) -> builtins.list[ScheduledTaskRun]:
        """Up to *limit* of a task's ``failed`` runs, newest first.

        One task-status index seek per trigger kind, merged, so the read never walks the
        task's other runs.
        """
        failed_code = encode_scheduled_task_run_status("failed")
        runs: builtins.list[ScheduledTaskRun] = []
        with self._session("list_failed_task_runs") as session:
            for kind in (None, *SCHEDULED_TASK_RUN_TRIGGER_KIND.values()):
                stmt = (
                    select(SqlScheduledTaskRun)
                    .where(
                        SqlScheduledTaskRun.workspace_id == current_workspace_id(),
                        SqlScheduledTaskRun.scheduled_task_id == scheduled_task_id,
                        SqlScheduledTaskRun.status == failed_code,
                        SqlScheduledTaskRun.trigger_kind.is_(None)
                        if kind is None
                        else SqlScheduledTaskRun.trigger_kind == kind,
                    )
                    .order_by(desc(SqlScheduledTaskRun.scheduled_at), desc(SqlScheduledTaskRun.id))
                    .limit(limit)
                )
                runs.extend(_run_to_entity(row) for row in session.execute(stmt).scalars())
        runs.sort(key=lambda run: (run.scheduled_at, run.id), reverse=True)
        return runs[:limit]

    def get_in_flight_run_for_conversation(
        self, conversation_id: str, *, running_since: int
    ) -> ScheduledTaskRun | None:
        """The conversation's starting or running run, held until *running_since* ages it out.

        Recovery can keep a starting run open past its lease while its launch is unsettled, so
        the stale-run cutoff, not the lease, bounds both statuses.
        """
        starting_code = encode_scheduled_task_run_status("starting")
        running_code = encode_scheduled_task_run_status("running")
        with self._session("select_in_flight_run_by_conversation") as session:
            stmt = (
                select(SqlScheduledTaskRun)
                .where(
                    SqlScheduledTaskRun.workspace_id == current_workspace_id(),
                    SqlScheduledTaskRun.conversation_id == conversation_id,
                    SqlScheduledTaskRun.status.in_((starting_code, running_code)),
                )
                .limit(_RUNNING_RUN_READ_LIMIT)
            )
            rows = list(session.execute(stmt).scalars())
            fresh = next((row for row in rows if _began(row) > running_since), None)
            if fresh is not None:
                return _run_to_entity(fresh)
            if len(rows) < _RUNNING_RUN_READ_LIMIT:
                return None
            # A full page of stale runs could hide a fresh one: busy, and clear one page.
            busy = _run_to_entity(rows[0])
            stale_task = next(
                (row.scheduled_task_id for row in rows if row.status == running_code), None
            )
        if stale_task is not None:
            self.has_unfinished_run(stale_task, running_since=running_since)
        return busy

    def get_running_run_by_conversation(self, conversation_id: str) -> ScheduledTaskRun | None:
        """Return the ``running`` run for a conversation, or ``None``.

        Workspace-scoped reverse lookup for the event-driven completion hook;
        backed by ``ix_scheduled_task_runs_conversation_status``, so a continued
        session's finished runs are not read. A conversation has at most one
        ``running`` run, so ``LIMIT 1`` is exact rather than lossy.
        """
        running_code = encode_scheduled_task_run_status("running")
        with self._session("select_running_run_by_conversation") as session:
            stmt = (
                select(SqlScheduledTaskRun)
                .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
                .where(SqlScheduledTaskRun.conversation_id == conversation_id)
                .where(SqlScheduledTaskRun.status == running_code)
                .limit(1)
            )
            row = session.execute(stmt).scalars().first()
            return _run_to_entity(row) if row is not None else None

    def has_starting_run_for_conversation(self, conversation_id: str) -> bool:
        """Whether a run that recorded this conversation is still ``starting``.

        Overlapping continue runs can each record the same session, so only
        existence is checked.
        """
        starting_code = encode_scheduled_task_run_status("starting")
        with self._session("select_starting_run_by_conversation") as session:
            stmt = (
                select(SqlScheduledTaskRun.id)
                .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
                .where(SqlScheduledTaskRun.conversation_id == conversation_id)
                .where(SqlScheduledTaskRun.status == starting_code)
                .limit(1)
            )
            return session.execute(stmt).first() is not None

    def list_stale_running_runs_for_tasks(
        self,
        scheduled_task_ids: builtins.list[str],
    ) -> builtins.list[ScheduledTaskRun]:
        """Return a page of these tasks' running runs past the stale-run age.

        Read at most ``_RUNNING_RUN_PAGE_SIZE`` (100), workspace-scoped and ordered
        ``scheduled_at DESC, id DESC`` within the page. Failing them removes them
        from the next read, so later reads reach the rest. Empty ids issue no query.
        """
        if not scheduled_task_ids:
            return []
        running_code = encode_scheduled_task_run_status("running")
        stale_before = now_epoch() - STALE_RUN_MAX_AGE_SECONDS
        if bounded_store_reads_p1_enabled():
            workspace_id = current_workspace_id()
            dialect_name = self._engine.dialect.name
            wrap_branches = dialect_name in {"sqlite", "cloudflare_d1"}
            canonical_ids: set[str] = set()
            passthrough_ids: builtins.list[str] = []
            for tid in dict.fromkeys(scheduled_task_ids):
                parsed = parse_uuid(tid)
                if parsed is not None:
                    canonical_ids.add(parsed)
                else:
                    passthrough_ids.append(tid)
            query_ids = sorted(canonical_ids) + passthrough_ids
            # Each UNION ALL branch binds (workspace_id, scheduled_task_id, status, limit) = 4
            # binds -> <=20 branches = 80 <= 100 D1 binds and <=20*200 = 4,000 <= 10,001 rows.
            branch_batch_size = 20
            branch_page_size = 200
            batches = list(batched(query_ids, branch_batch_size))
            multi_stmt = len(batches) > 1
            if multi_stmt:
                release_shared_read_session(self._engine)
            session_maker = self._unshared_session if multi_stmt else self._session
            stale_entities: builtins.list[ScheduledTaskRun] = []
            for batch in batches:
                branches = []
                for idx, tid in enumerate(batch):
                    branch = _seek_task_status(
                        select(SqlScheduledTaskRun)
                        .where(
                            SqlScheduledTaskRun.workspace_id == workspace_id,
                            SqlScheduledTaskRun.scheduled_task_id == tid,
                            SqlScheduledTaskRun.status == running_code,
                        )
                        .order_by(
                            asc(SqlScheduledTaskRun.trigger_kind),
                            asc(SqlScheduledTaskRun.scheduled_at),
                            asc(SqlScheduledTaskRun.id),
                        )
                        .limit(branch_page_size)
                    )
                    if wrap_branches and len(batch) > 1:
                        branches.append(select(branch.subquery(f"running_branch_{idx}")))
                    else:
                        branches.append(branch)
                stmt = branches[0] if len(branches) == 1 else union_all(*branches)
                with session_maker("list_stale_running_runs_for_tasks") as session:
                    if len(branches) == 1:
                        batch_rows = list(session.scalars(stmt).all())
                    else:
                        batch_rows = list(
                            session.scalars(select(SqlScheduledTaskRun).from_statement(stmt)).all()
                        )
                counts_by_task: dict[str, int] = {}
                for row in batch_rows:
                    counts_by_task[row.scheduled_task_id] = (
                        counts_by_task.get(row.scheduled_task_id, 0) + 1
                    )
                    ts = row.fired_at if row.fired_at is not None else row.scheduled_at
                    if ts <= stale_before:
                        stale_entities.append(_run_to_entity(row))
                        if len(stale_entities) >= _RUNNING_RUN_PAGE_SIZE:
                            break
                if len(stale_entities) >= _RUNNING_RUN_PAGE_SIZE:
                    break
                # Continue any task whose running runs hit the 200-row branch ceiling via
                # keyset pages over ix_scheduled_task_runs_task_status.
                full_tasks = [
                    tid for tid, count in counts_by_task.items() if count >= branch_page_size
                ]
                if full_tasks and not multi_stmt:
                    release_shared_read_session(self._engine)
                    session_maker = self._unshared_session
                    multi_stmt = True
                for tid in full_tasks:
                    # Seed continuation cursors from the initial branch so we never reread
                    # rows 1..branch_page_size on hot request paths.
                    task_rows = [row for row in batch_rows if row.scheduled_task_id == tid]
                    seen_ids = {row.id for row in task_rows}
                    null_rows = [row for row in task_rows if row.trigger_kind is None]
                    non_null_rows = [row for row in task_rows if row.trigger_kind is not None]
                    # On MySQL/SQLite/D1 NULLs sort first, so seeing any non-NULL row means
                    # the NULL partition is already exhausted. On PostgreSQL/CRDB NULLs sort
                    # last, so seeing any NULL row means the non-NULL partition is exhausted.
                    nulls_first = dialect_name in {"mysql", "sqlite", "cloudflare_d1"}
                    partitions: builtins.list[bool] = []
                    if not (nulls_first and non_null_rows):
                        partitions.append(True)
                    if not ((not nulls_first) and null_rows):
                        partitions.append(False)
                    for null_kind in partitions:
                        cursor_null: tuple[int, str] | None = (
                            (null_rows[-1].scheduled_at, null_rows[-1].id) if null_rows else None
                        )
                        cursor_non_null: tuple[int, int, str] | None = None
                        if non_null_rows:
                            last_nn = non_null_rows[-1]
                            assert last_nn.trigger_kind is not None
                            cursor_non_null = (
                                last_nn.trigger_kind,
                                last_nn.scheduled_at,
                                last_nn.id,
                            )
                        while len(stale_entities) < _RUNNING_RUN_PAGE_SIZE:
                            cont = _seek_task_status(
                                select(SqlScheduledTaskRun).where(
                                    SqlScheduledTaskRun.workspace_id == workspace_id,
                                    SqlScheduledTaskRun.scheduled_task_id == tid,
                                    SqlScheduledTaskRun.status == running_code,
                                    SqlScheduledTaskRun.trigger_kind.is_(None)
                                    if null_kind
                                    else SqlScheduledTaskRun.trigger_kind.is_not(None),
                                )
                            )
                            if null_kind:
                                if cursor_null is not None:
                                    cont = cont.where(
                                        self._cursor_after(
                                            (
                                                SqlScheduledTaskRun.scheduled_at,
                                                SqlScheduledTaskRun.id,
                                            ),
                                            cursor_null,
                                        )
                                    )
                                cont = cont.order_by(
                                    asc(SqlScheduledTaskRun.scheduled_at),
                                    asc(SqlScheduledTaskRun.id),
                                ).limit(branch_page_size)
                            else:
                                if cursor_non_null is not None:
                                    cont = cont.where(
                                        self._cursor_after(
                                            (
                                                SqlScheduledTaskRun.trigger_kind,
                                                SqlScheduledTaskRun.scheduled_at,
                                                SqlScheduledTaskRun.id,
                                            ),
                                            cursor_non_null,
                                        )
                                    )
                                cont = cont.order_by(
                                    asc(SqlScheduledTaskRun.trigger_kind),
                                    asc(SqlScheduledTaskRun.scheduled_at),
                                    asc(SqlScheduledTaskRun.id),
                                ).limit(branch_page_size)
                            with session_maker("list_stale_running_runs_for_tasks") as session:
                                page = list(session.scalars(cont).all())
                            for row in page:
                                if row.id in seen_ids:
                                    continue
                                seen_ids.add(row.id)
                                ts = row.fired_at if row.fired_at is not None else row.scheduled_at
                                if ts <= stale_before:
                                    stale_entities.append(_run_to_entity(row))
                                    if len(stale_entities) >= _RUNNING_RUN_PAGE_SIZE:
                                        break
                            if len(page) < branch_page_size:
                                break
                            last = page[-1]
                            if null_kind:
                                cursor_null = (last.scheduled_at, last.id)
                            else:
                                assert last.trigger_kind is not None
                                cursor_non_null = (last.trigger_kind, last.scheduled_at, last.id)
                        if len(stale_entities) >= _RUNNING_RUN_PAGE_SIZE:
                            break
                    if len(stale_entities) >= _RUNNING_RUN_PAGE_SIZE:
                        break
            stale_entities.sort(key=lambda r: (r.scheduled_at, r.id), reverse=True)
            return stale_entities[:_RUNNING_RUN_PAGE_SIZE]

        rows: builtins.list[SqlScheduledTaskRun] = []
        with self._session("list_stale_running_runs_for_tasks") as session:
            for task_ids in batched(sorted(set(scheduled_task_ids)), _TASK_ID_BATCH_SIZE):
                stmt = _seek_task_status(
                    select(SqlScheduledTaskRun)
                    .where(SqlScheduledTaskRun.workspace_id == current_workspace_id())
                    .where(SqlScheduledTaskRun.scheduled_task_id.in_(task_ids))
                    .where(SqlScheduledTaskRun.status == running_code)
                    .where(
                        func.coalesce(
                            SqlScheduledTaskRun.fired_at, SqlScheduledTaskRun.scheduled_at
                        )
                        <= stale_before
                    )
                    .limit(_RUNNING_RUN_PAGE_SIZE - len(rows))
                )
                rows.extend(session.scalars(stmt))
                if len(rows) >= _RUNNING_RUN_PAGE_SIZE:
                    break
        rows.sort(key=lambda row: (row.scheduled_at, row.id), reverse=True)
        return [_run_to_entity(r) for r in rows]

    def list_latest_runs_for_tasks(
        self,
        scheduled_task_ids: builtins.list[str],
    ) -> dict[str, LatestRunSummary]:
        """Return ``{task_id: summary}`` of each given task's latest run.

        One query per 500 requested tasks selects each in the current workspace with
        correlated ``LIMIT 1`` lookups of its newest run's columns, ordered ``scheduled_at
        DESC, id DESC`` like :meth:`list_runs`. Each lookup seeks
        ``ix_scheduled_task_runs_scheduled_task_id``, so each task reads one run
        however long its history. A task whose newest run is a retry that never
        started, other than one skipped while its host was offline, is read again for
        its newest run that is not one, in a fixed number of seeks (see ``_latest_run``).
        An offline-skipped retry counts only among the task's newest
        ``_OFFLINE_RETRY_LOOKBACK`` skipped retries; an older one is passed over like any
        other skipped retry. Tasks with no runs are absent from the map.
        """
        if not scheduled_task_ids:
            return {}
        workspace_id = current_workspace_id()

        def newest(column: Any) -> Any:
            return (
                select(column)
                .where(
                    SqlScheduledTaskRun.workspace_id == workspace_id,
                    SqlScheduledTaskRun.scheduled_task_id == SqlScheduledTask.id,
                )
                # The equal key columns let MySQL read the correlated lookup backward
                # from its newest run instead of sorting the task's whole history.
                .order_by(
                    desc(SqlScheduledTaskRun.workspace_id),
                    desc(SqlScheduledTaskRun.scheduled_task_id),
                    desc(SqlScheduledTaskRun.scheduled_at),
                    desc(SqlScheduledTaskRun.id),
                )
                .limit(1)
                # The status index holds the task's runs too, but not in time order.
                .with_hint(
                    SqlScheduledTaskRun,
                    "FORCE INDEX (ix_scheduled_task_runs_scheduled_task_id)",
                    "mysql",
                )
                .correlate(SqlScheduledTask)
                .scalar_subquery()
            )

        with self._session("list_latest_run_status_for_tasks") as session:
            rows = [
                row
                for task_ids in batched(sorted(set(scheduled_task_ids)), _TASK_ID_BATCH_SIZE)
                for row in session.execute(
                    select(
                        SqlScheduledTask.id,
                        newest(SqlScheduledTaskRun.status),
                        newest(SqlScheduledTaskRun.trigger_kind),
                        newest(SqlScheduledTaskRun.error_code),
                    ).where(
                        SqlScheduledTask.workspace_id == workspace_id,
                        SqlScheduledTask.id.in_(task_ids),
                    )
                )
            ]
            latest = {}
            for task_id, status, kind, error_code in rows:
                if status is None:
                    continue
                if _passes_over_newest(status, kind, error_code):
                    run = _latest_run(session, workspace_id, task_id)
                    if run is not None:
                        status, error_code = run.status, run.error_code
                latest[task_id] = LatestRunSummary(
                    status=decode_scheduled_task_run_status(status), error_code=error_code
                )
            return latest

    # ── Database scheduler ───────────────────────────────────────

    def _cursor_after(
        self,
        columns: tuple[Any, ...],
        cursor: tuple[Any, ...],
        *,
        inclusive: bool = False,
        descending: bool = False,
    ) -> ColumnElement[bool]:
        """MySQL needs scalar ranges to seek past a composite cursor."""
        return keyset_after(
            self._engine.dialect.name,
            columns,
            cursor,
            inclusive=inclusive,
            descending=descending,
        )

    def _refresh_schedule(self, row: SqlScheduledTask, after: int) -> None:
        """Recompute the saved next run; persistent mode completes exhausted schedules."""
        if row.state == encode_scheduled_task_state("completed"):
            # A schedule edit or resume re-evaluates a finished schedule.
            row.state = encode_scheduled_task_state("active")
        if not self._dispatch_enabled:
            row.next_run_at = None
            return
        row.next_run_at = self._next_run_after(row, after)
        if row.next_run_at is None and row.state == encode_scheduled_task_state("active"):
            row.state = encode_scheduled_task_state("completed")

    def _next_run_after(self, row: SqlScheduledTask, after: int) -> int | None:
        """The schedule's next occurrence after *after*, or a trigger's next poll if sooner."""
        task = _to_entity(row)
        next_run_at = next_scheduled_time(task, after)
        if (
            next_run_at is not None
            and self._trigger_poll_seconds is not None
            and is_trigger_automation(task)
        ):
            # The scheduler picks a trigger's polls, so a saved trigger polls this soon,
            # though never past its schedule's next occurrence.
            seconds = self._trigger_poll_seconds
            delay = seconds(task) if callable(seconds) else seconds
            next_run_at = min(next_run_at, after + delay)
        return next_run_at

    def _apply_failure_backoff(
        self, session: Session, task: SqlScheduledTask, run: SqlScheduledTaskRun, now: int
    ) -> bool:
        """Slow or pause a task that keeps failing to start; return whether it paused.

        The caller holds the task lock and has set *run*'s outcome. See the protocol.
        """
        if (
            # A timer keeps only its newest run, so it has no failures in a row to count.
            task.kind == _TIMER_KIND
            or task.state != encode_scheduled_task_state("active")
            or task.next_run_at is None
        ):
            return False

        def next_run_after(after: int) -> int | None:
            # Recording the outcome matters more than moving the next run.
            with contextlib.suppress(RRuleSearchError):
                return self._next_run_after(task, after)
            return None

        if run.status in _STARTED_RUN_STATUSES:
            # The automation can start again, so a wait it was given ends.
            task.next_run_at = min(task.next_run_at, next_run_after(now) or task.next_run_at)
            return False
        if run.status != _FAILED or run.trigger_kind != _SCHEDULE_KIND:
            return False
        failures, first_failed_at = _failed_starts_in_a_row(session, task)
        paused = (
            run.error_code in PAUSING_STARTUP_ERROR_CODES
            and failures >= FAILURE_PAUSE_COUNT
            and now - first_failed_at >= FAILURE_PAUSE_MIN_SPAN_S
            # An edit since this run was claimed may have fixed the cause.
            and (task.updated_at or 0) < (run.fired_at or 0)
        )
        if paused:
            task.state = encode_scheduled_task_state("paused")
            task.next_run_at = None
            task.updated_at = now
            _drop_ruled_out_retry(session, task, now)
            _drop_queued_run(session, task, now, "task_paused")
            notice = (
                f"Paused because the last {failures} scheduled runs failed to start. "
                "Once this is fixed, resume the automation."
            )
        else:
            wait = failure_backoff_s(failures)
            later = next_run_after(now + wait) if wait else None
            if later is None or later <= task.next_run_at:
                return False
            task.next_run_at = later
            notice = (
                f"The last {failures} scheduled runs failed to start, so the next one waits "
                "longer. Use Run now to try sooner."
            )
        run.error = f"{run.error.rstrip('. ')}. {notice}" if run.error else notice
        return paused

    def configure_dispatch(self, enabled: bool) -> None:
        """Select cursor maintenance before serving requests, using the app's release flag."""
        self._dispatch_enabled = enabled

    def configure_trigger_polling(
        self,
        seconds: int | Callable[[ScheduledTask], int] | None,
    ) -> None:
        """Set when a created, edited or resumed trigger automation first polls.

        The scheduler sets *seconds* when it picks trigger poll times itself; ``None``
        keeps each trigger's saved schedule. A callable is evaluated on each schedule refresh,
        so creation, edits and resume use the current policy without restarting the store.
        """
        self._trigger_poll_seconds = seconds

    def reset_dispatch_cursors(self) -> None:
        """Clear saved schedules in bounded transactions before starting legacy timers."""

        def write(
            session: Session, *, state: int, cursor: DispatchCursor | None
        ) -> DispatchCursor | None:
            columns = (
                SqlScheduledTask.next_run_at,
                SqlScheduledTask.workspace_id,
                SqlScheduledTask.id,
            )
            stmt = (
                select(*columns)
                .where(
                    SqlScheduledTask.state == state,
                    SqlScheduledTask.next_run_at.is_not(None),
                )
                .order_by(*columns)
                .limit(self._cleanup_batch_size)
                .with_for_update()
            )
            if cursor is not None:
                stmt = stmt.where(self._cursor_after(columns, cursor))
            rows = list(session.execute(stmt).tuples())
            if not rows:
                return None
            session.execute(
                update(SqlScheduledTask)
                .where(tuple_(*columns[1:]).in_([(row[1], row[2]) for row in rows]))
                .values(next_run_at=None)
            )
            next_run_at, workspace_id, task_id = rows[-1]
            assert next_run_at is not None
            return (next_run_at, workspace_id, task_id)

        for state in SCHEDULED_TASK_STATE.values():
            cursor: DispatchCursor | None = None
            while True:
                cursor = run_write_transaction(
                    self._session_immediate,
                    "reset_dispatch_cursor_page",
                    partial(write, state=state, cursor=cursor),
                )
                if cursor is None:
                    break

        def skip_pending(session: Session, *, cursor: TaskCursor | None) -> TaskCursor | None:
            columns = (SqlScheduledTaskRun.workspace_id, SqlScheduledTaskRun.id)
            stmt = (
                select(SqlScheduledTaskRun)
                .where(*_PENDING_RUN_FILTER)
                .order_by(*columns)
                .limit(self._cleanup_batch_size)
                .with_for_update()
            )
            if cursor is not None:
                stmt = stmt.where(self._cursor_after(columns, cursor))
            rows = list(session.scalars(stmt))
            timestamp = now_epoch()
            for row in rows:
                row.status = encode_scheduled_task_run_status("skipped")
                row.finished_at = timestamp
                row.error = "The persistent scheduler was turned off before this run started."
                row.error_code = "dispatch_disabled"
            return (rows[-1].workspace_id, rows[-1].id) if rows else None

        # Legacy timers never start pending Run now requests. Skip them so a later
        # switch back does not start requests made before the rollback.
        pending: TaskCursor | None = None
        while True:
            pending = run_write_transaction(
                self._session_immediate,
                "skip_pending_runs_page",
                partial(skip_pending, cursor=pending),
            )
            if pending is None:
                break

    def list_uninitialized_tasks(
        self, *, after: TaskCursor | None = None, limit: int = 100
    ) -> builtins.list[ScheduledTask]:
        """One indexed page of active tasks that have no saved next run time."""
        if limit < 1:
            raise ValueError("The uninitialized-task page size must be at least 1.")
        with self._session("discover_uninitialized_tasks") as session:
            columns = (SqlScheduledTask.workspace_id, SqlScheduledTask.id)
            stmt = (
                select(SqlScheduledTask)
                .where(
                    SqlScheduledTask.state == encode_scheduled_task_state("active"),
                    SqlScheduledTask.next_run_at.is_(None),
                )
                .order_by(
                    *(
                        columns
                        if self._engine.dialect.name == "mysql"
                        else (SqlScheduledTask.next_run_at, *columns)
                    )
                )
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(self._cursor_after(columns, after))
            return [_to_entity(row) for row in session.scalars(stmt)]

    def check_dispatch_support(self) -> None:
        """D1's REST driver auto-commits each statement and cannot roll back a claim."""
        if self._engine.dialect.name == "cloudflare_d1":
            raise NotImplementedError(
                "The persistent scheduler cannot use Cloudflare D1: its REST driver does not "
                "support the multi-statement transactions needed to create a run and advance "
                "its schedule together. Use a supported database backend, or disable "
                "automations_v2 to use the existing scheduler."
            )

    def initialize_next_run_at(self, task: ScheduledTask, next_run_at: int) -> bool:
        """Backfill an unchanged legacy task without overwriting edits or claims."""
        if task.workspace_id != current_workspace_id() or task.next_run_at is not None:
            return False

        def write(session: Session) -> bool:
            row = session.get(SqlScheduledTask, (task.workspace_id, task.id), with_for_update=True)
            if row is None or _to_entity(row) != task or task.state != "active":
                return False
            row.next_run_at = next_run_at
            return True

        return run_write_transaction(self._session_immediate, "initialize_schedule", write)

    def pause_invalid_schedule(self, task: ScheduledTask) -> bool:
        """Pause an invalid schedule only if no concurrent edit changed the snapshot."""
        if task.workspace_id != current_workspace_id() or task.state != "active":
            return False

        def write(session: Session) -> bool:
            row = session.get(SqlScheduledTask, (task.workspace_id, task.id), with_for_update=True)
            if row is None or _to_entity(row) != task:
                return False
            timestamp = now_epoch()
            row.state = encode_scheduled_task_state("paused")
            row.next_run_at = None
            row.updated_at = timestamp
            _drop_ruled_out_retry(session, row, timestamp)
            _drop_queued_run(session, row, timestamp, "task_paused")
            if not _skip_waiting_requests(session, row, timestamp, self._cleanup_batch_size):
                raise _RequestsStillWaiting
            return True

        return self._pause(
            task.id,
            lambda row: _to_entity(row) == task,
            write,
            "pause_invalid_schedule",
            check_owner=False,
        )

    def complete_schedule(self, task: ScheduledTask) -> bool:
        """Mark an exhausted schedule completed only if no concurrent edit changed it."""
        if (
            task.workspace_id != current_workspace_id()
            or task.state != "active"
            or task.next_run_at is not None
        ):
            return False

        def write(session: Session) -> bool:
            row = session.get(SqlScheduledTask, (task.workspace_id, task.id), with_for_update=True)
            if row is None or _to_entity(row) != task:
                return False
            row.state = encode_scheduled_task_state("completed")
            row.updated_at = now_epoch()
            return True

        return run_write_transaction(self._session_immediate, "complete_schedule", write)

    def list_due_tasks(
        self, now: int, *, after: DispatchCursor | None = None, limit: int = 100
    ) -> builtins.list[ScheduledTask]:
        """Indexed global discovery, keyset-paged past tasks owned by other replicas."""
        if limit < 1:
            raise ValueError("The page size (limit) for fetching due tasks must be at least 1.")
        with self._session("discover_due_tasks") as session:
            columns = (
                SqlScheduledTask.next_run_at,
                SqlScheduledTask.workspace_id,
                SqlScheduledTask.id,
            )
            stmt = (
                select(SqlScheduledTask)
                .where(
                    SqlScheduledTask.state == encode_scheduled_task_state("active"),
                    SqlScheduledTask.next_run_at <= now,
                )
                .order_by(*columns)
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(self._cursor_after(columns, after))
            return [_to_entity(row) for row in session.scalars(stmt)]

    def _record_due_occurrence(
        self,
        task: ScheduledTask,
        *,
        now: int,
        next_run_at: int | None,
        host_id: str | None,
        operation: str,
        run_values: Callable[[Session, SqlScheduledTask], dict[str, Any] | None],
    ) -> ScheduledTaskRun | None:
        """Lock/recheck the complete task snapshot, then advance and insert atomically.

        Comparing the full snapshot also catches same-second prompt/host edits;
        updated_at alone cannot serve as a revision. A uniqueness error rolls
        back the advance, as does any other write failure. Recording the final
        occurrence (``next_run_at=None``) marks the task completed. *run_values*
        returns the status columns of the occurrence's run, or ``None`` to change
        nothing.
        """
        self.check_dispatch_support()
        if next_run_at is not None and next_run_at <= now:
            raise ValueError(
                "Cannot record a due occurrence: next_run_at must be later than now, "
                "or None when no future run remains."
            )
        if (
            task.workspace_id != current_workspace_id()
            or task.state != "active"
            or task.next_run_at is None
            or task.next_run_at > now
        ):
            return None
        scheduled_at = task.next_run_at
        trigger_key = scheduled_trigger_key(scheduled_at)
        run_id = uuid.uuid4().hex

        def write(session: Session) -> ScheduledTaskRun | None:
            row = session.get(SqlScheduledTask, (task.workspace_id, task.id), with_for_update=True)
            if row is None or _to_entity(row) != task:
                return None
            values = run_values(session, row)
            if values is None:
                return None
            existing = session.scalar(
                select(SqlScheduledTaskRun.id).where(
                    SqlScheduledTaskRun.workspace_id == task.workspace_id,
                    SqlScheduledTaskRun.scheduled_task_id == task.id,
                    SqlScheduledTaskRun.trigger_key == trigger_key,
                )
            )
            row.next_run_at = next_run_at
            if next_run_at is None:
                # Completing changes the task's visible state, unlike advancing the cursor.
                row.state = encode_scheduled_task_state("completed")
                row.updated_at = now
            if existing is not None:
                return None
            if row.kind != _TIMER_KIND:
                _supersede_waiting_retry(session, row, now)
            run = SqlScheduledTaskRun(
                workspace_id=task.workspace_id,
                id=run_id,
                scheduled_task_id=task.id,
                scheduled_at=scheduled_at,
                trigger_key=trigger_key,
                trigger_kind=_SCHEDULE_KIND,
                host_id=host_id,
                **values,
            )
            session.add(run)
            return _run_to_entity(run)

        return run_write_transaction(self._session_immediate, operation, write)

    def claim_scheduled_run(
        self,
        task: ScheduledTask,
        *,
        now: int,
        next_run_at: int | None,
        host_id: str | None,
        lease_seconds: int,
        running_since: int | None = None,
    ) -> ScheduledTaskRun | None:
        """Record the due occurrence as ``starting`` under a lease; see the protocol.

        A timer's claim waits for its previous run to finish, then deletes it.
        """
        if lease_seconds <= 0:
            raise ValueError(
                "Cannot claim a scheduled run: lease_seconds must be greater than zero."
            )

        follows_hand_back = False

        def starting(session: Session, row: SqlScheduledTask) -> dict[str, Any] | None:
            nonlocal follows_hand_back
            if row.kind == _TIMER_KIND:
                handed_back = _clear_timer_history(session, row)
                if handed_back is None:
                    # The previous firing is still on its way; a later poll claims this one.
                    return None
                follows_hand_back = handed_back
            if running_since is not None:
                unfinished = _has_unfinished_run(session, row.workspace_id, row.id, running_since)
                if unfinished is None:
                    # Stale runs may hide a newer one: clear a page and decide on a later poll.
                    _fail_stale_runs(session, row, running_since)
                if unfinished is not False:
                    # A run started after the scheduler looked, such as a retry another
                    # replica claimed, or the check can't tell yet.
                    return None
            return {
                "status": _STARTING,
                "fired_at": now,
                "lease_expires_at": now + lease_seconds,
                "prompt_dispatch": _NOT_DISPATCHED,
            }

        run = self._record_due_occurrence(
            task,
            now=now,
            next_run_at=next_run_at,
            host_id=host_id,
            operation="claim_occurrence",
            run_values=starting,
        )
        if run is not None and follows_hand_back:
            run.follows_hand_back = True
        return run

    def skip_scheduled_occurrence(
        self, task: ScheduledTask, *, now: int, next_run_at: int
    ) -> bool:
        """Lock/recheck the task snapshot, then advance past its due occurrence with no run.

        The snapshot check matches :meth:`claim_scheduled_run`, so a concurrent edit,
        claim or skip makes this one a no-op.
        """
        self.check_dispatch_support()
        if next_run_at <= now:
            raise ValueError("Cannot skip a scheduled run: next_run_at must be later than now.")
        if (
            task.workspace_id != current_workspace_id()
            or task.state != "active"
            or task.next_run_at is None
            or task.next_run_at > now
        ):
            return False

        def write(session: Session) -> bool:
            row = session.get(SqlScheduledTask, (task.workspace_id, task.id), with_for_update=True)
            if row is None or _to_entity(row) != task:
                return False
            row.next_run_at = next_run_at
            return True

        return run_write_transaction(self._session_immediate, "skip_occurrence", write)

    def skip_overlapping_occurrence(
        self,
        task: ScheduledTask,
        *,
        now: int,
        next_run_at: int,
        host_id: str | None,
        running_since: int | None,
        error_code: str = "previous_run_active",
    ) -> ScheduledTaskRun | None:
        """Record the due occurrence as ``skipped``; see the protocol."""

        def skipped(session: Session, row: SqlScheduledTask) -> dict[str, Any] | None:
            if running_since is not None:
                unfinished = _has_unfinished_run(session, row.workspace_id, row.id, running_since)
                if unfinished is None:
                    # Stale runs may hide a newer one: clear a page and decide on a later poll.
                    _fail_stale_runs(session, row, running_since)
                if not unfinished:
                    # No run is known to be going; a later poll starts this occurrence.
                    return None
            return _skipped_run_values(now, error_code)

        return self._record_due_occurrence(
            task,
            now=now,
            next_run_at=next_run_at,
            host_id=host_id,
            operation="skip_overlapping_run",
            run_values=skipped,
        )

    def queue_overlapping_occurrence(
        self, task: ScheduledTask, *, now: int, next_run_at: int | None, host_id: str | None
    ) -> ScheduledTaskRun | None:
        """Record the due occurrence as pending, or ``skipped`` when one already is.

        Whether one is queued is read under the task lock, so two replicas can't
        both queue one.
        """

        def queued(session: Session, row: SqlScheduledTask) -> dict[str, Any]:
            if _has_queued_run(session, row.workspace_id, row.id):
                return _skipped_run_values(now, "queue_full")
            return {"status": encode_scheduled_task_run_status("scheduled")}

        return self._record_due_occurrence(
            task,
            now=now,
            next_run_at=next_run_at,
            host_id=host_id,
            operation="queue_overlapping_run",
            run_values=queued,
        )

    def has_queued_run(self, task: ScheduledTask) -> bool:
        """Read without a lock; :meth:`queue_overlapping_occurrence` checks again under one."""
        with self._session("select_queued_task_run") as session:
            return _has_queued_run(session, task.workspace_id, task.id)

    def get_run_task(self, run: ScheduledTaskRun) -> ScheduledTask | None:
        """The task a run belongs to, or ``None`` once it is deleted."""
        with self._session("select_run_task") as session:
            row = session.get(SqlScheduledTask, (run.workspace_id, run.scheduled_task_id))
            if row is None or row.state == encode_scheduled_task_state("deleted"):
                return None
            return _to_entity(row)

    def request_manual_run(
        self, task: ScheduledTask, *, now: int, trigger_key: str, host_id: str | None
    ) -> ScheduledTaskRun | None:
        """Insert under the task lock, so a concurrent delete either wins or purges the run."""
        if task.workspace_id != current_workspace_id():
            return None
        run_id = uuid.uuid4().hex

        def write(session: Session) -> ScheduledTaskRun | None:
            row = session.get(SqlScheduledTask, (task.workspace_id, task.id), with_for_update=True)
            if row is None or row.state == encode_scheduled_task_state("deleted"):
                return None
            authorized_session = manual_session_id(trigger_key)
            if authorized_session is not None and (
                row.session_id != authorized_session
                or row.session_mode != encode_scheduled_task_session_mode("continue")
            ):
                raise OmnigentError(
                    "The automation target changed; retry the request", code=ErrorCode.CONFLICT
                )
            run = SqlScheduledTaskRun(
                workspace_id=task.workspace_id,
                id=run_id,
                scheduled_task_id=task.id,
                status=encode_scheduled_task_run_status("scheduled"),
                scheduled_at=now,
                trigger_key=trigger_key,
                trigger_kind=_trigger_kind_code(trigger_key),
                host_id=host_id,
            )
            session.add(run)
            return _run_to_entity(run)

        return run_write_transaction(self._session_immediate, "request_manual_run", write)

    def list_event_triggered_tasks(
        self, *, provider: str, after: str | None = None, limit: int = 500
    ) -> tuple[builtins.list[ScheduledTask], str | None]:
        """The active tasks for *provider* among one primary-key page of the workspace's tasks.

        No column marks an event trigger, so each page reads *limit* tasks of any kind
        and keeps the ones whose prompt carries a trigger for *provider*.

        :returns: Those tasks, and the cursor for the next page, or ``None`` after the last.
        """
        if limit < 1:
            raise ValueError("The event-triggered task page size must be at least 1.")
        with self._session("list_event_triggered_tasks") as session:
            stmt = (
                select(SqlScheduledTask)
                .where(SqlScheduledTask.workspace_id == current_workspace_id())
                .order_by(SqlScheduledTask.id)
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(SqlScheduledTask.id > after)
            rows = list(session.scalars(stmt))
        tasks = [
            task
            for task in (_to_entity(row) for row in rows)
            if task.state == "active"
            and task.trigger_config is not None
            and task.trigger_config.get("provider") == provider
        ]
        return tasks, rows[-1].id if len(rows) == limit else None

    def record_event_run(
        self,
        task: ScheduledTask,
        *,
        now: int,
        trigger_key: str,
        host_id: str | None,
        max_runs_per_minute: int,
    ) -> EventRunOutcome:
        """Record a pending run for one event under the task lock, like a Run now request.

        The run's unique ``trigger_key`` makes a redelivered event a ``"duplicate"``.
        """
        if task.workspace_id != current_workspace_id():
            return "inactive"
        if not trigger_key.startswith("event:"):
            raise ValueError("An event run's trigger key must start with 'event:'.")
        workspace_id = task.workspace_id

        def write(session: Session) -> EventRunOutcome:
            row = session.get(SqlScheduledTask, (workspace_id, task.id), with_for_update=True)
            stored_trigger = split_event_trigger(row.prompt)[0] if row is not None else None
            if (
                row is None
                or row.state != encode_scheduled_task_state("active")
                or stored_trigger is None
                or task.trigger_config is None
            ):
                return "inactive"
            if stored_trigger != task.trigger_config or row.session_id != task.session_id:
                # Matched against a cached copy: the caller matches the stored task again.
                return "stale"
            task_runs = (
                SqlScheduledTaskRun.workspace_id == workspace_id,
                SqlScheduledTaskRun.scheduled_task_id == task.id,
            )
            if session.scalar(
                select(SqlScheduledTaskRun.id).where(
                    *task_runs, SqlScheduledTaskRun.trigger_key == trigger_key
                )
            ):
                return "duplicate"
            # The task's newest runs from the last minute, by the scheduled-at index, at most
            # twice the cap: past that many runs of any kind in a minute is over the cap too.
            recent_keys = session.scalars(
                select(SqlScheduledTaskRun.trigger_key)
                .where(
                    *task_runs,
                    SqlScheduledTaskRun.scheduled_at > now - _EVENT_RATE_WINDOW_SECONDS,
                )
                .order_by(SqlScheduledTaskRun.scheduled_at.desc(), SqlScheduledTaskRun.id.desc())
                .limit(2 * max_runs_per_minute)
            ).all()
            event_runs = sum(1 for key in recent_keys if key and key.startswith("event:"))
            if event_runs >= max_runs_per_minute or len(recent_keys) >= 2 * max_runs_per_minute:
                # One visible skip per minute, keyed so further drops add no rows.
                limit_key = f"rate_limited:{now // _EVENT_RATE_WINDOW_SECONDS}"
                if (
                    session.scalar(
                        select(SqlScheduledTaskRun.id).where(
                            *task_runs, SqlScheduledTaskRun.trigger_key == limit_key
                        )
                    )
                    is None
                ):
                    session.add(
                        SqlScheduledTaskRun(
                            workspace_id=workspace_id,
                            id=uuid.uuid4().hex,
                            scheduled_task_id=task.id,
                            status=encode_scheduled_task_run_status("skipped"),
                            scheduled_at=now,
                            finished_at=now,
                            trigger_key=limit_key,
                            error=(
                                f"The automation started {max_runs_per_minute} runs in a "
                                "minute; later events in this minute were dropped."
                            ),
                            error_code="rate_limited",
                        )
                    )
                return "rate_limited"
            session.add(
                SqlScheduledTaskRun(
                    workspace_id=workspace_id,
                    id=uuid.uuid4().hex,
                    scheduled_task_id=task.id,
                    status=encode_scheduled_task_run_status("scheduled"),
                    scheduled_at=now,
                    trigger_key=trigger_key,
                    host_id=host_id,
                )
            )
            return "recorded"

        return run_write_transaction(self._session_immediate, "record_event_run", write)

    def record_event_runs(
        self,
        task: ScheduledTask,
        *,
        events: Sequence[tuple[str, int]],
        now: int,
        max_runs_per_minute: int,
    ) -> dict[str, EventRunOutcome]:
        """Record pending runs for several events of one task in one write. See protocol."""
        keys = list(dict.fromkeys(key for key, _ in events))
        if task.workspace_id != current_workspace_id():
            return dict.fromkeys(keys, "inactive")
        if any(not key.startswith("event:") for key in keys):
            raise ValueError("An event run's trigger key must start with 'event:'.")
        workspace_id = task.workspace_id
        recorded_at = dict(events)
        dialect = self._engine.dialect.name

        def write(session: Session) -> dict[str, EventRunOutcome]:
            row = session.get(SqlScheduledTask, (workspace_id, task.id), with_for_update=True)
            stored_trigger = split_event_trigger(row.prompt)[0] if row is not None else None
            if (
                row is None
                or row.state != encode_scheduled_task_state("active")
                or stored_trigger is None
                or task.trigger_config is None
            ):
                return dict.fromkeys(keys, "inactive")
            if stored_trigger != task.trigger_config or row.session_id != task.session_id:
                return dict.fromkeys(keys, "stale")
            task_runs = (
                SqlScheduledTaskRun.workspace_id == workspace_id,
                SqlScheduledTaskRun.scheduled_task_id == task.id,
            )
            outcomes: dict[str, EventRunOutcome] = {}
            # The workspace and task predicates bind two parameters besides the keys.
            per_list = _bulk_insert_max_rows(dialect, 1) - 2
            for start in range(0, len(keys), per_list):
                chunk = keys[start : start + per_list]
                for key in session.scalars(
                    select(SqlScheduledTaskRun.trigger_key).where(
                        *task_runs, SqlScheduledTaskRun.trigger_key.in_(chunk)
                    )
                ):
                    if key is not None:
                        outcomes[key] = "duplicate"
            fresh = [key for key in keys if key not in outcomes]
            if not fresh:
                return outcomes
            # As for one event: the newest runs of the last minute, at most twice the cap.
            recent_keys = session.scalars(
                select(SqlScheduledTaskRun.trigger_key)
                .where(
                    *task_runs,
                    SqlScheduledTaskRun.scheduled_at > now - _EVENT_RATE_WINDOW_SECONDS,
                )
                .order_by(SqlScheduledTaskRun.scheduled_at.desc(), SqlScheduledTaskRun.id.desc())
                .limit(2 * max_runs_per_minute)
            ).all()
            event_runs = sum(1 for key in recent_keys if key and key.startswith("event:"))
            room = max(
                0,
                min(max_runs_per_minute - event_runs, 2 * max_runs_per_minute - len(recent_keys)),
            )
            accepted, dropped = fresh[:room], fresh[room:]
            if dropped:
                _record_rate_limit_skip(session, task, now, max_runs_per_minute)
                for key in dropped:
                    outcomes[key] = "rate_limited"
            if accepted:
                pending = encode_scheduled_task_run_status("scheduled")
                first_id = _ordered_run_ids(len(accepted))
                rows = [
                    {
                        "workspace_id": workspace_id,
                        "id": next(first_id),
                        "scheduled_task_id": task.id,
                        "status": pending,
                        "scheduled_at": recorded_at[key],
                        "trigger_key": key,
                        "host_id": occurrence_host_id(task, key),
                    }
                    for key in accepted
                ]
                per_insert = _bulk_insert_max_rows(dialect, len(rows[0]))
                for start in range(0, len(rows), per_insert):
                    session.execute(
                        _insert_skipping_recorded(dialect, rows[start : start + per_insert])
                    )
                for key in accepted:
                    outcomes[key] = "recorded"
                key = (workspace_id, task.id)
                with self._prune_lock:
                    after = self._prune_cursors.get(key)
                resume = _prune_event_runs(session, dialect, workspace_id, task.id, after)
                with self._prune_lock:
                    if resume is None:
                        self._prune_cursors.pop(key, None)
                    else:
                        self._prune_cursors[key] = resume
            return outcomes

        return run_write_transaction(self._session_immediate, "record_event_runs", write)

    def list_pending_runs(
        self, *, after: TaskCursor | None = None, limit: int = 100
    ) -> builtins.list[ScheduledTaskRun]:
        """Seek the expired-claims index: pending runs have status ``scheduled`` and no lease."""
        if limit < 1:
            raise ValueError("The page size (limit) for fetching pending runs must be at least 1.")
        with self._session("discover_pending_runs") as session:
            columns = (SqlScheduledTaskRun.workspace_id, SqlScheduledTaskRun.id)
            stmt = (
                select(SqlScheduledTaskRun)
                .where(*_PENDING_RUN_FILTER)
                .order_by(*columns)
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(self._cursor_after(columns, after))
            return [_run_to_entity(row) for row in session.scalars(stmt)]

    def claim_pending_run(
        self,
        run: ScheduledTaskRun,
        *,
        now: int,
        lease_seconds: int,
        queued_task: ScheduledTask | None = None,
    ) -> tuple[ScheduledTask, ScheduledTaskRun] | None:
        """Lock the task, then the run, matching deletion's lock order.

        A queued occurrence starts only for *queued_task*, the task as the scheduler
        read it to decide; see the protocol.
        """
        self.check_dispatch_support()
        if lease_seconds <= 0:
            raise ValueError(
                "Cannot claim a pending run: lease_seconds must be greater than zero."
            )
        if run.workspace_id != current_workspace_id():
            return None
        return run_write_transaction(
            self._session_immediate,
            "claim_pending_run",
            partial(
                _claim_pending_in,
                run=run,
                now=now,
                lease_seconds=lease_seconds,
                queued_task=queued_task,
            ),
        )

    def claim_pending_event_runs(
        self,
        run: ScheduledTaskRun,
        *,
        now: int,
        lease_seconds: int,
        limit: int,
    ) -> tuple[ScheduledTask, ScheduledTaskRun, builtins.list[ScheduledTaskRun]] | None:
        """Claim an event run with the task's other pending event runs. See protocol."""
        self.check_dispatch_support()
        if lease_seconds <= 0:
            raise ValueError(
                "Cannot claim a pending run: lease_seconds must be greater than zero."
            )
        if run.workspace_id != current_workspace_id():
            return None

        def write(
            session: Session,
        ) -> tuple[ScheduledTask, ScheduledTaskRun, builtins.list[ScheduledTaskRun]] | None:
            claimed = _claim_pending_in(
                session,
                run=run,
                now=now,
                lease_seconds=lease_seconds,
                queued_task=None,
                behind_event_retry=True,
            )
            if claimed is None:
                return None
            task, leader = claimed
            followers = (
                _claim_event_followers(session, leader, now=now, limit=limit - 1)
                if events_share_hosts(task)
                else []
            )
            return task, leader, followers

        return run_write_transaction(self._session_immediate, "claim_pending_event_runs", write)

    def renew_starting_run(
        self,
        run_id: str,
        *,
        now: Callable[[], float],
        lease_seconds: int,
        dispatching: bool = False,
        followers: Sequence[str] = (),
    ) -> ScheduledTaskRun | None:
        """Only the executor actively preparing this startup may call this method.

        Expired startups are returned unchanged: a late heartbeat must not
        revive them. Read the clock after acquiring the row lock on every attempt.
        Completed/running rows are likewise never modified. *dispatching* also
        records, with the renewal, that the run's prompt is about to leave the executor.
        """
        if lease_seconds <= 0:
            raise ValueError(
                "Cannot renew a startup lease: its duration (lease_seconds) must be "
                "greater than zero."
            )

        def write(session: Session) -> ScheduledTaskRun | None:
            row = session.get(
                SqlScheduledTaskRun, (current_workspace_id(), run_id), with_for_update=True
            )
            timestamp = int(now())
            if row is None:
                return None
            if (
                row.status == encode_scheduled_task_run_status("starting")
                and row.lease_expires_at is not None
                and row.lease_expires_at > timestamp
            ):
                shared = row.lease_expires_at
                row.lease_expires_at = max(row.lease_expires_at, timestamp + lease_seconds)
                if dispatching:
                    row.prompt_dispatch = _DISPATCHED
                if followers:
                    # The runs claimed with it keep sharing its lease.
                    session.execute(
                        update(SqlScheduledTaskRun)
                        .where(
                            SqlScheduledTaskRun.workspace_id == row.workspace_id,
                            SqlScheduledTaskRun.id.in_(list(followers)),
                            SqlScheduledTaskRun.status == _STARTING,
                            SqlScheduledTaskRun.lease_expires_at == shared,
                        )
                        .values(
                            lease_expires_at=row.lease_expires_at,
                            prompt_dispatch=row.prompt_dispatch,
                        )
                    )
            return _run_to_entity(row)

        return run_write_transaction(self._session_immediate, "renew_startup_lease", write)

    def list_expired_starting_runs(
        self, now: int, *, after: DispatchCursor | None = None, limit: int = 100
    ) -> builtins.list[ScheduledTaskRun]:
        """Find expired startup leases across workspaces; running sessions are excluded."""
        if limit < 1:
            raise ValueError(
                "The page size (limit) for fetching runs with expired startup leases "
                "must be at least 1."
            )
        with self._session("discover_expired_startups") as session:
            columns = (
                SqlScheduledTaskRun.lease_expires_at,
                SqlScheduledTaskRun.workspace_id,
                SqlScheduledTaskRun.id,
            )
            stmt = (
                select(SqlScheduledTaskRun)
                .where(
                    SqlScheduledTaskRun.status == encode_scheduled_task_run_status("starting"),
                    SqlScheduledTaskRun.lease_expires_at <= now,
                )
                .order_by(*columns)
                .limit(limit)
            )
            if after is not None:
                stmt = stmt.where(self._cursor_after(columns, after))
            return [_run_to_entity(row) for row in session.scalars(stmt)]

    def transition_starting_run(
        self,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        status: str,
        expired: bool = False,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        retryable: bool = False,
        followers: Sequence[str] = (),
        failure_backoff: bool = False,
    ) -> ScheduledTaskRun | None:
        """Transition only a matching startup lease.

        A ``failed`` or ``skipped`` transition with *retryable* records the occurrence's
        next retry, when the task has one left, in the same write. The runs claimed with
        this one (*followers*) get the same outcome; see the protocol.
        """
        if status not in {"starting", "running", "succeeded", "failed", "skipped"}:
            raise ValueError(
                f"Cannot update a starting run to status {status!r}. "
                "Expected 'starting', 'running', 'succeeded', 'failed', or 'skipped'."
            )
        if status == "succeeded" and not expired and conversation_id is None:
            raise ValueError(
                "An executor records 'succeeded' for a starting run only with the "
                "conversation_id of the continued session it delivered a prompt into. "
                "Recovery records it after finding that the run's session already finished."
            )
        if status == "starting" and (expired or conversation_id is None):
            raise ValueError(
                "Keeping a run in 'starting' requires a conversation_id to attach its "
                "session and an unexpired startup lease (expired=False)."
            )
        if run.workspace_id != current_workspace_id():
            return None

        def write(session: Session) -> ScheduledTaskRun | None:
            task = session.get(
                SqlScheduledTask, (run.workspace_id, run.scheduled_task_id), with_for_update=True
            )
            row = session.get(
                SqlScheduledTaskRun, (run.workspace_id, run.id), with_for_update=True
            )
            timestamp = int(now())
            if (
                row is None
                or row.status != encode_scheduled_task_run_status("starting")
                or row.lease_expires_at is None
                or row.lease_expires_at != run.lease_expires_at
                or (row.lease_expires_at <= timestamp) != expired
            ):
                return None
            if conversation_id is not None:
                row.conversation_id = conversation_id
            outcome = status
            row.status = encode_scheduled_task_run_status(outcome)
            if outcome != "starting":
                row.lease_expires_at = None
            row.finished_at = timestamp if outcome in {"succeeded", "failed", "skipped"} else None
            row.error = error
            row.error_code = error_code
            paused_task = (
                failure_backoff
                and task is not None
                and self._apply_failure_backoff(session, task, row, timestamp)
            )
            result = _run_to_entity(row)
            result.paused_task = paused_task
            retried = False
            if retryable and outcome in {"failed", "skipped"} and task is not None:
                retried = _schedule_retry(session, task, row, timestamp)
            _mirror_on_followers(
                session,
                row,
                followers,
                lease_expires_at=run.lease_expires_at,
                status=outcome,
                # Only a retry that waits delivers them; with none, they fail with it.
                returned=retried,
                timestamp=timestamp,
            )
            if (
                task is not None
                and task.kind == _TIMER_KIND
                and task.state == encode_scheduled_task_state("completed")
                and row.status in _FINISHED_RUN_STATUSES
            ):
                # A one-shot timer whose only firing is decided can never fire again.
                task.state = encode_scheduled_task_state("deleted")
                task.updated_at = timestamp
            _purge_finished_deleted_task(session, task, row)
            return result

        return run_write_transaction(self._session_immediate, "finish_startup", write)

    def hand_back_timer_firing(
        self,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        host_id: str | None,
        due_at: int | None = None,
    ) -> ScheduledTaskRun | None:
        """Lock the task, then the run, as finishing a startup does. See protocol."""
        if run.workspace_id != current_workspace_id():
            return None

        def write(session: Session) -> ScheduledTaskRun | None:
            task = session.get(
                SqlScheduledTask, (run.workspace_id, run.scheduled_task_id), with_for_update=True
            )
            row = session.get(
                SqlScheduledTaskRun, (run.workspace_id, run.id), with_for_update=True
            )
            timestamp = int(now())
            if (
                row is None
                or row.status != encode_scheduled_task_run_status("starting")
                or row.lease_expires_at != run.lease_expires_at
                or row.lease_expires_at is None
                or row.lease_expires_at <= timestamp
            ):
                return None
            row.status = encode_scheduled_task_run_status("skipped")
            row.lease_expires_at = None
            row.finished_at = timestamp
            if task is None or task.state == encode_scheduled_task_state("deleted"):
                row.error = "the timer was cancelled before this firing went out"
                row.error_code = "timer_cancelled"
                result = _run_to_entity(row)
                _purge_finished_deleted_task(session, task, row)
                return result
            row.error = (
                f"the timer's session moved to host {host_id}"
                if host_id is not None
                else "the timer's session moved to the workspace's default route"
            )
            row.error_code = "timer_host_moved"
            task.host_id = host_id
            # Later than the claimed occurrence, so the next claim gets its own trigger key.
            task.next_run_at = max(timestamp + 1, due_at or 0)
            if task.state == encode_scheduled_task_state("completed"):
                task.state = encode_scheduled_task_state("active")
            task.updated_at = timestamp
            return _run_to_entity(row)

        return run_write_transaction(self._session_immediate, "hand_back_timer_firing", write)

    def defer_timer_firing(
        self,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        retry_at: int,
        deadline: int,
        error: str,
        error_code: str,
    ) -> ScheduledTaskRun | None:
        """Lock the task, then the run, as handing a firing back does. See protocol."""
        if run.workspace_id != current_workspace_id():
            return None

        def write(session: Session) -> ScheduledTaskRun | None:
            task = session.get(
                SqlScheduledTask, (run.workspace_id, run.scheduled_task_id), with_for_update=True
            )
            row = session.get(
                SqlScheduledTaskRun, (run.workspace_id, run.id), with_for_update=True
            )
            timestamp = int(now())
            if (
                row is None
                or row.status != encode_scheduled_task_run_status("starting")
                or row.lease_expires_at != run.lease_expires_at
                or row.lease_expires_at is None
                or row.lease_expires_at <= timestamp
            ):
                return None
            # Later than the claimed occurrence, so the next claim gets its own trigger key.
            # The commit can come well after *retry_at* was chosen, so the deadline is
            # checked against this time.
            due_at = max(retry_at, timestamp + 1)
            if due_at > deadline:
                return _run_to_entity(row)
            row.status = encode_scheduled_task_run_status("skipped")
            row.lease_expires_at = None
            row.finished_at = timestamp
            if task is None or task.state == encode_scheduled_task_state("deleted"):
                row.error = "the timer was cancelled before this firing went out"
                row.error_code = "timer_cancelled"
                result = _run_to_entity(row)
                _purge_finished_deleted_task(session, task, row)
                return result
            row.error = error
            row.error_code = error_code
            task.next_run_at = due_at
            if task.state == encode_scheduled_task_state("completed"):
                task.state = encode_scheduled_task_state("active")
            task.updated_at = timestamp
            return _run_to_entity(row)

        return run_write_transaction(self._session_immediate, "defer_timer_firing", write)
