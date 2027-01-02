"""A connection rule's watcher, run by the same steps as a Slack link's manager."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_rules import (
    RULE_CHANGED,
    ConnectionRule,
    ConnectionRuleStore,
)
from omnigent.factory.beta.slack_manager import ensure_manager, retire_and_delete
from omnigent.factory.beta.store import BetaRevisionConflictError
from omnigent.factory.managed_tasks import WatcherTarget

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.slack_trigger import ManagerPlacement
    from omnigent.factory.team import FactoryTeam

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
    return OmnigentError(RULE_CHANGED, code=ErrorCode.CONFLICT)


def saved_watcher(factory: FactoryRuntime, rule: ConnectionRule) -> bool:
    """Whether *rule* is stored and its watcher's task still exists, which is what Slack's link
    save asks of a retry before it checks the host."""
    stored = ConnectionRuleStore(factory.beta).get(rule.project_id, rule.id)
    tasks = factory.slack_manager_tasks()
    if stored is None or not stored.manager_task_id or tasks is None:
        return False
    return tasks.get(stored.manager_task_id) is not None


def save_rule(
    factory: FactoryRuntime,
    project: Project,
    rule: ConnectionRule,
    agent: tuple[str, tuple[str, ...]] | None,
    placement: ManagerPlacement | None,
    team: FactoryTeam | None,
    actor: str | None,
) -> None:
    """Insert *rule* once per source and start its watcher, as Slack's link save does. The
    rule and its watcher are its owner's; *actor* asked.

    With no *placement*, :func:`saved_watcher` found the stored rule's task, so a retry reads
    it and writes nothing. A retry whose earlier start left no task starts the watcher again.
    """
    rules = ConnectionRuleStore(factory.beta)
    try:
        if agent is None or placement is None:
            raise BetaRevisionConflictError(RULE_CHANGED)
        if not rules.put(rule):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        factory.queue_usage(
            "connection.added",
            project_id=rule.project_id,
            user_id=actor,
            author="person",
            props={"provider": rule.provider},
        )
    except BetaRevisionConflictError:
        stored = rules.get(rule.project_id, rule.id)
        if stored is None:
            raise _changed() from None
        # The same source under another request is a second rule, whatever its events.
        if stored.request_key != rule.request_key:
            raise OmnigentError(
                "This project already has a rule for that source", code=ErrorCode.CONFLICT
            ) from None
        if agent is None or placement is None:
            return
    agent_id, mcp_services = agent
    ensure_manager(
        factory,
        project,
        rule_target(rule),
        agent_id,
        placement=placement,
        team=team,
        actor=actor,
        mcp_services=mcp_services,
    )


def retire_rule(
    factory: FactoryRuntime,
    rule: ConnectionRule,
    *,
    team: FactoryTeam | None,
    actor: str | None,
) -> str | None:
    """Retire the rule's watcher, then delete the rule; returns the deleted task's id."""

    def delete(expected: dict[str, Any]) -> bool:
        try:
            removed = factory.beta.delete_with_claim(
                rule.project_id,
                "connection_rule",
                rule.id,
                claim_kind=None,
                expected_metadata=expected,
            )
        except BetaRevisionConflictError:
            raise _changed() from None
        return removed is not None

    return retire_and_delete(
        factory, rule_target(rule), delete, team=team, actor=actor, retry="Delete"
    )
