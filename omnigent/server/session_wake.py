"""Start a session's runner in the background, once, when a delivery finds it asleep."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from enum import StrEnum
from typing import Any

import cachetools

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError

_logger = logging.getLogger(__name__)


class SessionWakeOutcome(StrEnum):
    """The completed wake's action, including starts deliberately left alone.

    RUNNER_CHANGED means a move or another start claimed or bound the runner first.
    """

    DEFERRED = "deferred"
    LAUNCHED = "launched"
    HOST_NOT_READY = "host_not_ready"
    HOST_CHANGED = "host_changed"
    RUNNER_CHANGED = "runner_changed"
    FAILED = "failed"
    ALREADY_RUNNING = "already_running"


# One background start per session that a delivery found without a connected runner.
wake_starts: WorkspaceScopedCache[str, asyncio.Task[SessionWakeOutcome]] = WorkspaceScopedCache()
# Failed starts in a row per session, and when the next may run (relaunch backoff).
# Bounded like this module's other per-session caches; an evicted session just starts again.
wake_start_failures: WorkspaceScopedCache[str, tuple[int, float]] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=2048)
)
# A host can reconnect without delivering its held input, so success cannot reset this gap.
_held_turn_wake_started_at: WorkspaceScopedCache[str, float] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=2048)
)
# The clock those backoffs run on.
wake_clock = time.monotonic


def wake_due(session_id: str, *, attended: bool = False) -> bool:
    """Whether a wake may start this session now: no start of it is running or backing off.

    An *attended* wake, which a person is waiting on, skips the failure backoff.
    """
    running = wake_starts.get(session_id)
    if running is not None and not running.done():
        return False
    if attended:
        return True
    failed = wake_start_failures.get(session_id)
    return failed is None or wake_clock() >= failed[1]


def start_held_turn_wake(
    conv: Conversation,
    app_state: Any,
    conversation_store: Any,
    runner_router: Any,
    *,
    failure_message: str,
    person_authored: bool = False,
) -> asyncio.Task[SessionWakeOutcome] | None:
    """Space held-turn wake starts without changing ordinary wakes or failure backoff.

    Only a scheduled task records a start; skipped attempts never extend the gap.
    A turn a person wrote starts like a message in the session: it skips this gap and
    failure backoff, but not a start already running, and still records its start.
    """
    from omnigent.server.managed_hosts import UNATTENDED_RELAUNCH_BACKOFF_BASE_S

    now = wake_clock()
    previous = _held_turn_wake_started_at.get(conv.id)
    gapped = previous is not None and now - previous < UNATTENDED_RELAUNCH_BACKOFF_BASE_S
    if gapped and not person_authored:
        return None
    task = start_session_wake(
        conv,
        app_state,
        conversation_store,
        runner_router,
        failure_message=failure_message,
        attended=person_authored,
    )
    if task is not None:
        _held_turn_wake_started_at[conv.id] = now
    return task


def start_session_wake(
    conv: Conversation,
    app_state: Any,
    conversation_store: Any,
    runner_router: Any,
    *,
    request: Any = None,
    failure_message: str,
    runner_only: bool = False,
    expected_host_id: str | None = None,
    attended: bool = False,
) -> asyncio.Task[SessionWakeOutcome] | None:
    """Start *conv*'s runner in the background unless a start is running or backing off.

    The caller doesn't wait; a delivery retries once the runner is up. *request* keeps the
    wake on the route a person's request came by, and is ``None`` for server-internal callers.
    *failure_message* is the log line for a failed start, with one ``%s`` for the session id.
    *runner_only* forbids host recovery. *expected_host_id* pins the checked host binding.
    Without *runner_only*, that host may still be resumed or relaunched; its binding
    is checked before starting and at runner bind. LAUNCHED also covers riding another
    flight's runner.
    *attended* means a person is waiting, as on a message they sent: the start skips the
    failure backoff here and in the launch tracker, and a failure still extends it.
    The task reports its outcome; ``None`` means deduplication or backoff prevented scheduling.
    """
    if not wake_due(conv.id, attended=attended):
        return None
    failed = wake_start_failures.get(conv.id)

    async def start() -> SessionWakeOutcome:
        from omnigent.server.routes._sessions.helpers import ManagedLaunchWaitTimeoutError
        from omnigent.server.routes._sessions.orchestration import WAKE_LABEL_KEYS
        from omnigent.server.routes.sessions import (
            _query_host_runner_status,
            ensure_runner_connected,
        )

        started = False
        outcome = SessionWakeOutcome.FAILED

        def report(value: SessionWakeOutcome) -> None:
            nonlocal outcome
            outcome = value

        try:
            # Wake labels come from the store; other caller labels, like MCP selections, stay.
            current = await asyncio.to_thread(
                conversation_store.get_conversation, conv.id, label_keys=WAKE_LABEL_KEYS
            )
            if current is None or current.archived:
                return SessionWakeOutcome.DEFERRED
            if expected_host_id is not None and current.host_id != expected_host_id:
                return SessionWakeOutcome.HOST_CHANGED
            labels = {
                key: value for key, value in conv.labels.items() if key not in WAKE_LABEL_KEYS
            }
            labels.update(current.labels)
            current = dataclasses.replace(current, labels=labels)
            checked_host_binding = current if expected_host_id is not None else None
            host_registry = getattr(app_state, "host_registry", None)
            host_conn = (
                host_registry.get(current.host_id)
                if host_registry is not None and current.host_id is not None
                else None
            )
            if (
                host_registry is not None
                and host_conn is not None
                and current.runner_id is not None
            ):
                # Relaunch only a runner its host says is gone. One that's alive, signing in,
                # or not reported on may still be coming, and is never replaced.
                checked_host_binding = None
                status = await _query_host_runner_status(
                    host_conn, host_registry, current.runner_id
                )
                if status not in ("dead", "unknown"):
                    if expected_host_id is not None:
                        refreshed = await asyncio.to_thread(
                            conversation_store.get_conversation, conv.id, label_keys=()
                        )
                        if refreshed is None or refreshed.host_id != expected_host_id:
                            return SessionWakeOutcome.HOST_CHANGED
                    return SessionWakeOutcome.DEFERRED
            runner_client, _ = await ensure_runner_connected(
                session_id=conv.id,
                conv=current,
                app_state=app_state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                request=request,
                unattended=not attended,
                runner_only=runner_only,
                expected_host_id=expected_host_id,
                on_outcome=report,
                **(
                    {"_checked_host_binding": checked_host_binding}
                    if checked_host_binding is not None
                    else {}
                ),
            )
            started = runner_client is not None
            if started and outcome == SessionWakeOutcome.FAILED:
                outcome = SessionWakeOutcome.LAUNCHED
        except Exception as error:
            if isinstance(error, OmnigentError) and error.code == ErrorCode.WRONG_REPLICA:
                return SessionWakeOutcome.DEFERRED
            if isinstance(error, ManagedLaunchWaitTimeoutError):
                # The launch keeps going past the wait, and its tracker records how it ends.
                return SessionWakeOutcome.DEFERRED
            outcome = SessionWakeOutcome.FAILED
            _logger.info(failure_message, conv.id, exc_info=True)
        if outcome == SessionWakeOutcome.HOST_CHANGED or (
            runner_only and outcome == SessionWakeOutcome.HOST_NOT_READY
        ):
            return outcome
        if started:
            wake_start_failures.pop(conv.id, None)
        else:
            from omnigent.server.managed_hosts import unattended_relaunch_backoff_s

            # A runner that keeps exiting isn't relaunched on every poll.
            failures = (failed[0] if failed is not None else 0) + 1
            retry_at = wake_clock() + unattended_relaunch_backoff_s(failures)
            wake_start_failures[conv.id] = (failures, retry_at)
        return outcome

    task = asyncio.create_task(start(), name=f"session-wake-{conv.id}")
    wake_starts[conv.id] = task

    def forget(done: asyncio.Task[SessionWakeOutcome]) -> None:
        if wake_starts.get(conv.id) is done:
            wake_starts.pop(conv.id, None)

    task.add_done_callback(forget)
    return task
