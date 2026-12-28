"""Offline health of a connection's watcher, shared by every provider."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from omnigent.entities import Conversation, ScheduledTask
from omnigent.factory.beta.slack_manager import (
    INITIALIZING_FIELD,
    STARTING_TIMEOUT_SECONDS,
    _start_failure,
    start_failed_reason,
)
from omnigent.factory.beta.watcher_ownership import watcher_owned
from omnigent.factory.managed_tasks import ConnectionProvider, WatcherTarget, watcher_target
from omnigent.stores.conversation_store import (
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    failed_managed_launch_reason,
    failed_unbound_startup,
)

# "starting" is reserved for watchers that provisioning marks as initializing.
WatcherState = Literal["needs_repair", "starting", "paused", "healthy", "lead_not_started"]
WatcherAction = Literal["repair_watcher", "reconnect_account", "delivery_recovery"]
GrantObservation = Literal["ok", "revoked", "unknown"]
# The session labels the failed-start check reads; a caller's bounded session read includes them.
STARTUP_LABEL_KEYS = (STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)


@dataclass(frozen=True)
class WatcherHealth:
    """Safe presentation data; identities and raw startup errors never leave this boundary."""

    state: WatcherState
    action: WatcherAction | None = None
    reason: str | None = None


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
    expected_agent: str | None = None,
    grant: GrantObservation = "unknown",
    can_manage: bool = False,
) -> WatcherHealth:
    """Evaluate observations a caller already read; *payload* is the connection's document.

    *expected_agent* None skips the agent check. Revoked grants come first; readers get no action.
    """

    def decide() -> WatcherHealth:
        repair = WatcherHealth("needs_repair", "repair_watcher" if provider.repairable else None)
        if task is None or not watcher_owned(provider, payload, task):
            return repair if lead_started() else replace(repair, state="lead_not_started")
        created = payload.get(provider.created_task_field)
        if payload.get("manager_task_id") != task.id or created != task.id:
            return repair
        failure = _start_failure(payload, task)
        if task.state == "paused" and failure is not None:
            return replace(repair, reason=start_failed_reason(provider, failure))
        if (
            not watcher_matches(task, target, canonical=canonical)
            or (expected_agent is not None and task.agent_id != expected_agent)
            or task_has_grants
        ):
            return repair
        sandbox = task.execution_target == "managed_sandbox"
        if sandbox and session is not None and failed_unbound_startup(session):
            launch = failed_managed_launch_reason(session) or "the sandbox did not start"
            return replace(repair, reason=start_failed_reason(provider, launch))
        desired = payload.get("desired_state", "paused" if task.state == "paused" else "active")
        initializing = payload.get(INITIALIZING_FIELD) == task.id
        if task.session_id is None or (
            initializing and session is not None and session.host_id is None
        ):
            # A watcher with no session is starting while its marked first start can still run.
            if failure is not None:
                return replace(repair, reason=start_failed_reason(provider, failure))
            if not initializing:
                return repair
            if task.state == "paused" and desired == "paused":
                return WatcherHealth("paused")
            if task.state != "active":
                return repair
            if time.time() - task.created_at >= STARTING_TIMEOUT_SECONDS:
                return replace(repair, reason="The watcher didn't finish starting.")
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
            or task.state != desired
        ):
            return repair
        if task.state == "paused":
            return WatcherHealth("paused")
        if not lead_started():
            return WatcherHealth("lead_not_started", "delivery_recovery")
        return WatcherHealth("healthy")

    health = WatcherHealth("needs_repair", "reconnect_account") if grant == "revoked" else decide()
    return health if can_manage else replace(health, action=None)
