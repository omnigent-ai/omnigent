"""Offline health of a connection's watcher, shared by every provider."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from omnigent.entities import Conversation, ScheduledTask, SessionPermission
from omnigent.factory.beta.watcher_ownership import is_current_watcher, watcher_owned
from omnigent.factory.connection_ids import WATCH_STATUSES, WatchStatus
from omnigent.factory.managed_tasks import (
    ConnectionProvider,
    WatcherTarget,
    connection_label,
    start_failed_reason,
    watcher_target,
)
from omnigent.factory.team import TEAM_EXECUTION_UNAVAILABLE
from omnigent.server.scheduled.schedule import next_scheduled_time
from omnigent.stores.conversation_store import (
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    failed_managed_launch_reason,
    failed_unbound_startup,
)

# "starting" is a marked first start, or a start or Repair still in progress.
WatcherState = Literal["needs_repair", "starting", "paused", "healthy", "lead_not_started"]
WatcherAction = Literal["repair_watcher", "reconnect_account", "delivery_recovery"]
# Whether the watcher's account can read: a revoked grant, or a rule watcher's own report.
GrantObservation = Literal["revoked", "unknown"] | WatchStatus
# The connection marks the one watcher whose first start creates its session on its first fire.
INITIALIZING_FIELD = "manager_initializing"
START_FAILURE_FIELD = "manager_start_failure"
# The read status a rule's watcher last reported, with the task that reported it.
WATCH_STATUS_FIELD = "watch_status"
# How an otherwise healthy watcher's reported status shows: an account that can't read needs
# reconnecting, a watcher without tools needs Repair, and a gap in its reads is only noted.
_REPORTED: Mapping[WatchStatus, tuple[WatcherState, WatcherAction | None, str]] = {
    "access_denied": (
        "needs_repair",
        "reconnect_account",
        "{name} refused this watcher's account access to its source.",
    ),
    "account_mismatch": (
        "needs_repair",
        "reconnect_account",
        "This watcher's {name} tools use another account than this rule's.",
    ),
    "tools_missing": ("needs_repair", "repair_watcher", "This watcher has no {name} tools."),
    "history_unavailable": (
        "healthy",
        None,
        "This watcher couldn't read all {name} history since its last check.",
    ),
    "rate_limited": ("healthy", None, "{name} rate limited this watcher; it retries next run."),
    "timeout": ("healthy", None, "A {name} read timed out; the watcher retries next run."),
}
# Bound the marked watcher's first start; Repair creates a watcher with a fresh clock.
STARTING_TIMEOUT_SECONDS = 20 * 60
# A connection's manager operation left this long may be taken over.
MANAGER_OPERATION_TIMEOUT_SECONDS = 10 * 60


def manager_operation_expired(operation: Any, now: float) -> bool:
    return (
        isinstance(operation, dict)
        and type(operation.get("started_at")) is int
        and operation["started_at"] <= int(now) - MANAGER_OPERATION_TIMEOUT_SECONDS
    )


def holds_manager_operation(payload: Mapping[str, Any] | None, operation: Any, now: float) -> bool:
    """Whether the connection *payload* still holds *operation*, the caller's, unexpired."""
    return (
        payload is not None
        and payload.get("manager_operation") == operation
        and not manager_operation_expired(operation, now)
    )


def _first_start_deadline(task: ScheduledTask) -> int:
    """A marked first start's timeout counts from its first scheduled fire: under the legacy
    scheduler or a custom ``on_fire``, a watcher first fires on the hour, not at creation."""
    active = replace(task, state="active")  # A paused watcher keeps its deadline.
    first = next_scheduled_time(active, task.created_at)
    return (task.created_at if first is None else first) + STARTING_TIMEOUT_SECONDS


@dataclass(frozen=True)
class WatcherHealth:
    """Safe presentation data; identities and raw startup errors never leave this boundary."""

    state: WatcherState
    action: WatcherAction | None = None
    reason: str | None = None


# A watcher Repair rebuilds; the one repair shape every connection's health starts from.
NEEDS_REPAIR = WatcherHealth("needs_repair", "repair_watcher")


def health_view(health: WatcherHealth, *, can_manage: bool) -> dict[str, Any]:
    """A connection's health as its reader sees it; only a manager sees the action and why."""
    if not can_manage:
        return {"state": health.state}
    return {"state": health.state, "action": health.action, "reason": health.reason}


def watcher_matches(
    task: ScheduledTask, target: WatcherTarget, *, canonical: Mapping[str, Any] | None
) -> bool:
    """A live private continuation whose header names *target*, in *canonical* form if given."""
    return (
        task.kind == "automation"
        and task.session_mode == "continue"
        and task.project_id is None
        and task.state not in ("deleted", "completed")
        and watcher_target(task.prompt) == target
        and all(getattr(task, name) == value for name, value in (canonical or {}).items())
    )


def watcher_session_label_keys() -> tuple[str, ...]:
    """The session labels health reads, so a bounded session read includes them."""
    from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL
    from omnigent.server.scheduled.fire import continued_session_label_keys

    return (
        *continued_session_label_keys(),
        MANAGER_TARGET_LABEL,
        STARTUP_LABEL,
        STARTUP_SETTLED_BY_LABEL,
        *STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    )


def manager_session_matches(
    task: ScheduledTask, source: Conversation | None, *, target: str
) -> bool:
    """Whether *source* is *task*'s own top-level continuation for the watcher *target*."""
    from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    return not (
        source is None
        or source.archived
        or source.project_id is not None
        or source.parent_conversation_id is not None
        or source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) != task.id
        or source.agent_id != task.agent_id
        or (
            source.labels.get(MANAGER_TARGET_LABEL) is not None
            and source.labels[MANAGER_TARGET_LABEL] != target
        )
    )


def watcher_session_usable(
    task: ScheduledTask,
    session: Conversation | None,
    *,
    target: str,
    grants: Callable[[], tuple[Sequence[SessionPermission], str | None] | None],
    problem: Callable[[], tuple[str, str] | None],
) -> bool:
    """Whether *session* is *task*'s private continuation; a mismatch reads nothing more.

    *grants* reads the session's first page of direct grants and its cursor, or gives None
    without a permission store; the only grant must be the task owner's. *problem* runs the
    continued-session check.
    """
    from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL

    # A team's watcher runs as no person, so no person's session continues it.
    if task.owner_team is not None:
        return False
    if not manager_session_matches(task, session, target=target) or problem() is not None:
        return False
    observed = grants()
    if observed is None:
        return task.user_id is None
    rows, after = observed
    return (
        after is None
        and len(rows) == 1
        and rows[0].user_id == (task.user_id or RESERVED_USER_LOCAL)
        and rows[0].level == LEVEL_OWNER
    )


def observed_watcher_health(
    provider: ConnectionProvider,
    payload: dict[str, Any],
    task: ScheduledTask | None,
    *,
    target: WatcherTarget,
    session: Callable[[str], Conversation | None],
    session_grants: Callable[
        [Conversation], tuple[Sequence[SessionPermission], str | None] | None
    ],
    session_problem: Callable[[ScheduledTask, Conversation], tuple[str, str] | None],
    task_has_grants: Callable[[str], bool],
    lead_started: Callable[[], bool],
    configuration: Mapping[str, Any] | None,
    can_manage: bool = False,
) -> WatcherHealth:
    """Read an owned watcher's task grants, then its session and continued-session check,
    then judge it against its canonical *configuration*. Another account's task reads nothing
    more: its ownership decides. Without a configuration, this server can't run the watcher."""
    if configuration is None:
        return WatcherHealth("needs_repair", reason=unsupported_watcher(provider))
    source: Conversation | None = None
    shared = usable = False
    grant: GrantObservation = "unknown"
    if task is not None and watcher_owned(provider, payload, task):
        owned: ScheduledTask = task
        grant = watch_status(payload, owned) or grant
        shared = task_has_grants(owned.id)
        source = session(owned.session_id) if owned.session_id else None
        if source is not None:
            current: Conversation = source
            usable = watcher_session_usable(
                owned,
                current,
                target=f"{target.project_id}:{target.connection_id}",
                grants=lambda: session_grants(current),
                problem=lambda: session_problem(owned, current),
            )
    return watcher_health(
        provider,
        payload,
        task,
        source,
        target=target,
        lead_started=lead_started,
        task_has_grants=shared,
        session_usable=usable,
        canonical=configuration,
        grant=grant,
        can_manage=can_manage,
    )


def unsupported_watcher(provider: ConnectionProvider) -> str:
    return f"This server can't run this {provider.name} watcher."


def start_failure(payload: dict[str, Any], task: ScheduledTask) -> str | None:
    """The give-up reason, if it belongs to *task*; a later watcher never inherits another's."""
    failure = payload.get(START_FAILURE_FIELD)
    if isinstance(failure, dict) and failure.get("task_id") == task.id:
        reason = failure.get("reason")
        return reason if isinstance(reason, str) else None
    return None


def watch_status(payload: Mapping[str, Any], task: ScheduledTask) -> WatchStatus | None:
    """The read status *task* last reported; a later watcher never inherits another's."""
    reported = payload.get(WATCH_STATUS_FIELD)
    if not isinstance(reported, dict) or reported.get("task_id") != task.id:
        return None
    status = reported.get("status")
    return status if status in WATCH_STATUSES else None


def watcher_health(
    provider: ConnectionProvider,
    payload: dict[str, Any],
    task: ScheduledTask | None,
    session: Conversation | None,
    *,
    target: WatcherTarget,
    lead_started: Callable[[], bool],
    task_has_grants: bool,
    session_usable: bool,
    canonical: Mapping[str, Any] | None = None,
    grant: GrantObservation = "unknown",
    can_manage: bool = False,
) -> WatcherHealth:
    """Evaluate observations a caller already read; *payload* is the connection's document.

    Revoked grants come first; a rule watcher's reported read status changes only an
    otherwise healthy watcher's health. Readers get no action.
    *lead_started* is called at most once, and only when the answer depends on it.
    """

    def decide() -> WatcherHealth:
        repair = NEEDS_REPAIR
        operation = payload.get("manager_operation")
        # A start or Repair holds polling while it runs, before its watcher may exist.
        if operation is not None and (task is None or is_current_watcher(provider, payload, task)):
            if manager_operation_expired(operation, time.time()):
                reason = "A previous repair did not finish; click Repair. Polling is held."
                return replace(repair, reason=reason)
            return WatcherHealth("starting", reason="Repair is in progress; polling is held.")
        if task is None or not watcher_owned(provider, payload, task):
            return repair if lead_started() else replace(repair, state="lead_not_started")
        if not is_current_watcher(provider, payload, task):
            return repair
        failure = start_failure(payload, task)
        if task.state == "paused" and failure is not None:
            return replace(repair, reason=start_failed_reason(provider, failure))
        if not watcher_matches(task, target, canonical=canonical) or task_has_grants:
            return repair
        initializing = payload.get(INITIALIZING_FIELD) == task.id
        sandbox = task.execution_target == "managed_sandbox"
        # An active marked first start retries a failed launch until its attempts run out.
        retrying = initializing and task.state == "active"
        if sandbox and session is not None and not retrying and failed_unbound_startup(session):
            launch = failed_managed_launch_reason(session) or "the sandbox did not start"
            return replace(repair, reason=start_failed_reason(provider, launch))
        desired = payload.get("desired_state", "paused" if task.state == "paused" else "active")
        # A failed start's session is replaced on retry, so only a usable one may retry.
        if task.session_id is None or (
            initializing
            and sandbox
            and session is not None
            and session.host_id is None
            and session_usable
        ):
            # A watcher with no session is starting while its marked first start can still run.
            if failure is not None:
                return replace(repair, reason=start_failed_reason(provider, failure))
            if not initializing:
                return repair
            if task.state == "paused" and desired == "paused":
                return WatcherHealth("paused")
            if time.time() >= _first_start_deadline(task):
                return replace(repair, reason="The watcher didn't finish starting.")
            if task.state != "active" or desired != "active":
                return repair
            return WatcherHealth(
                "starting",
                reason=f"Starting the {provider.name} manager… If a start fails, it retries "
                "in a few minutes, up to 3 times.",
            )
        # A managed sandbox has no host between launches; the failed-start check judges it.
        if (
            session is None
            or session.id != task.session_id
            or (not sandbox and session.host_id is None)
            or not session_usable
        ):
            return repair
        if task.state != desired:
            reason = f"This {provider.name} watcher is paused; Repair in Connections resumes it."
            return replace(repair, reason=reason if task.state == "paused" else None)
        if task.state == "paused":
            return WatcherHealth("paused")
        if not lead_started():
            return WatcherHealth("lead_not_started", "delivery_recovery")
        # A team's watcher is ready, but this server refuses every run of it.
        reason = TEAM_EXECUTION_UNAVAILABLE if task.owner_team else None
        return WatcherHealth("healthy", reason=reason)

    health = WatcherHealth("needs_repair", "reconnect_account") if grant == "revoked" else decide()
    if health == WatcherHealth("healthy") and grant in _REPORTED:
        state, action, reason = _REPORTED[grant]
        health = WatcherHealth(state, action, reason.format(name=provider.name))
    return health if can_manage else replace(health, action=None)


def run_refusal(provider: ConnectionProvider, health: WatcherHealth) -> str | None:
    """Why a watcher in *health* may not fire; None when it may."""
    if health.state in ("healthy", "lead_not_started", "starting"):
        return None
    if health.state == "paused":
        return f"This {connection_label(provider)} is paused in Connections."
    return health.reason or f"Use Connections to repair this {provider.name} watcher."
