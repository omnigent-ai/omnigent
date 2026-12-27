"""Offline health of a connection rule's watcher, shared by the rule reads."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from omnigent.entities import Conversation, ScheduledTask
from omnigent.factory.beta.connection_rules import ConnectionRule
from omnigent.factory.beta.slack_manager import manager_session_matches
from omnigent.factory.managed_tasks import WatcherTarget, watcher_target

# "starting" is reserved for watchers that provisioning marks as initializing.
WatcherState = Literal["needs_repair", "starting", "paused", "healthy", "lead_not_started"]
WatcherAction = Literal["repair_watcher", "reconnect_account", "delivery_recovery"]
GrantObservation = Literal["ok", "revoked", "unknown"]


@dataclass(frozen=True)
class WatcherHealth:
    """Safe presentation data; identities and raw startup errors never leave this boundary."""

    state: WatcherState
    action: WatcherAction | None = None
    reason: str | None = None


def watcher_health(
    rule: ConnectionRule,
    task: ScheduledTask | None,
    session: Conversation | None,
    *,
    project_agent_id: str | None,
    lead_started: bool,
    grant: GrantObservation,
    can_manage: bool,
    task_owned: bool,
    task_has_grants: bool,
    session_usable: bool,
) -> WatcherHealth:
    """Evaluate stored observations without querying stores, hosts or providers.

    Callers supply ownership (``owns_scheduled_task``), task sharing and the
    continuation's authorization and compatibility as ``session_usable``. A revoked
    account grant takes action priority. Readers get no action.
    """
    health = _watcher_health(
        rule,
        task,
        session,
        project_agent_id=project_agent_id,
        lead_started=lead_started,
        task_owned=task_owned,
        task_has_grants=task_has_grants,
        session_usable=session_usable,
    )
    if grant == "revoked":
        health = WatcherHealth("needs_repair", "reconnect_account")
    return health if can_manage else replace(health, action=None)


def _watcher_health(
    rule: ConnectionRule,
    task: ScheduledTask | None,
    session: Conversation | None,
    *,
    project_agent_id: str | None,
    lead_started: bool,
    task_owned: bool,
    task_has_grants: bool,
    session_usable: bool,
) -> WatcherHealth:
    repair = WatcherHealth("needs_repair", "repair_watcher")
    if (
        task is None
        or task.id != rule.manager_task_id
        or not task_owned
        or task.user_id != rule.account_ref.principal_user_id
        or watcher_target(task.prompt)
        != WatcherTarget(rule.project_id, rule.id, "connection_rule")
        or task_has_grants
        or task.agent_id != project_agent_id
        or task.state != rule.desired_state
    ):
        return repair
    if task.session_id is None or session is None or session.id != task.session_id:
        return repair
    if (
        not session_usable
        or session.host_id is None
        or not manager_session_matches(task, session, target=f"{rule.project_id}:{rule.id}")
    ):
        return repair
    if task.state == "paused":
        return WatcherHealth("paused")
    if not lead_started:
        return WatcherHealth("lead_not_started", "delivery_recovery")
    return WatcherHealth("healthy")
