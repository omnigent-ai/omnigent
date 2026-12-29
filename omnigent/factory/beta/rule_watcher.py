"""A connection rule's watcher, run by the same steps as a Slack link's manager."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_rules import ConnectionRule, ConnectionRuleStore
from omnigent.factory.beta.slack_link import manager_operation
from omnigent.factory.beta.slack_manager import (
    cleanup_pending_manager,
    ensure_manager,
    retire_watcher,
)
from omnigent.factory.beta.store import BetaRevisionConflictError
from omnigent.factory.managed_tasks import WatcherTarget

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.slack_trigger import ManagerPlacement

#: A rule's id comes from its project and source alone, so one source holds one rule.
_RULE_ID_NAMESPACE = uuid.UUID("8f3b6a52-0c4e-4d7a-9b1e-5d2c7e9a4f61")


def rule_id(project_id: str, provider_instance: str, scope_key: str) -> str:
    return uuid.uuid5(_RULE_ID_NAMESPACE, f"{project_id}/{provider_instance}/{scope_key}").hex


def rule_target(rule: ConnectionRule) -> WatcherTarget:
    return WatcherTarget(rule.project_id, rule.id, "connection_rule", rule.provider)


def rule_payload(rule: ConnectionRule) -> dict[str, Any]:
    """*rule* as its document reads. Shallow: an unknown key may nest past asdict's reach."""
    return {**rule.extra, **vars(rule), "account_ref": vars(rule.account_ref)}


def _changed() -> OmnigentError:
    return OmnigentError("The connection rule changed; retry", code=ErrorCode.CONFLICT)


def save_rule(
    factory: FactoryRuntime,
    project: Project,
    rule: ConnectionRule,
    agent: tuple[str, tuple[str, ...]],
    placement: ManagerPlacement,
) -> None:
    """Insert *rule* once per source and start its watcher; a retry finishes the same start."""
    rules = ConnectionRuleStore(factory.beta)
    try:
        if not rules.put(rule, expected_revision=None):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    except BetaRevisionConflictError:
        stored = rules.get(rule.project_id, rule.id)
        if stored is None:
            raise _changed() from None
        # The same source under another request is a second rule, whatever its events.
        if stored.request_key != rule.request_key:
            raise OmnigentError(
                "This project already has a rule for that source", code=ErrorCode.CONFLICT
            ) from None
        if stored.manager_task_id is not None and stored.manager_operation is None:
            return
    agent_id, mcp_services = agent
    ensure_manager(
        factory,
        project,
        rule_target(rule),
        agent_id,
        placement=placement,
        mcp_services=mcp_services,
    )


def retire_rule(factory: FactoryRuntime, rule: ConnectionRule, *, actor: str | None) -> str | None:
    """Retire the rule's watcher, then delete the rule; returns the deleted task's id."""
    target = rule_target(rule)
    tasks = factory.slack_manager_tasks()
    with manager_operation(factory.beta, target, deleting=True) as payload:
        task_id = payload.get("manager_task_id")
        if task_id and tasks is None:
            raise OmnigentError("Automations are unavailable", code=ErrorCode.CONFLICT)
        cleanup_pending_manager(factory, target, payload, actor=actor)
        retired = None
        if task_id and tasks is not None:
            previous = tasks.get(task_id)
            retired = retire_watcher(
                factory,
                tasks,
                target,
                payload,
                owner=actor,
                actor=actor,
                snapshot=previous,
                sandbox=previous,
                retry="Delete",
            )
        # Slow retirement can outlive the operation; never delete a rule changed since.
        expected = {"manager_task_id": task_id, "manager_operation": payload["manager_operation"]}
        try:
            factory.beta.delete_with_claim(
                rule.project_id,
                "connection_rule",
                rule.id,
                claim_kind=None,
                expected_metadata=expected,
            )
        except BetaRevisionConflictError:
            raise _changed() from None
    return None if retired == "manager_reference_cleared" else task_id
