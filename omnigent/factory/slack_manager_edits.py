"""Server guards for automations owned by a Factory Slack link."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.managed_tasks import (
    MANAGED_CONNECTION_MESSAGE,
    managed_run_problem,
    managed_task_message,
    managed_tasks,
    management_documents,
    watcher_target,
)
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.slack_trigger import factory_target
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.entities import ScheduledTask


WATCHER_SETTINGS_MESSAGE = (
    "This automation is run by the project's Slack link. "
    "Use Connections to pause, resume, repair or unlink it."
)


def manager_mutation_guard(
    request: Request, task: ScheduledTask, action: str
) -> Callable[[ScheduledTask], None] | None:
    """Read the marked task's project once, then guard its binding-owned mutations.

    A project opt-out keeps its watchers managed: they stay inert and cannot run.
    """
    marker = watcher_target(task.prompt)
    if marker is not None and marker.kind == "connection_rule":
        factory = getattr(request.app.state, "factory", None)
        if (
            factory is None
            or not factory.may_be_enabled()
            or not factory.enabled_for(task.user_id)
        ):
            return None

        if not factory.beta_ready():
            raise OmnigentError(MANAGED_CONNECTION_MESSAGE, code=ErrorCode.CONFLICT)

        from omnigent.factory.beta.connection_rules import ConnectionRule
        from omnigent.factory.beta.watcher_ownership import OWNERSHIP_READ_ERRORS

        runtime = factory
        try:
            project = runtime.project(marker.project_id, refresh_gate=False)
            opted_in = project is not None and factory_enabled(project.config)
        except OWNERSHIP_READ_ERRORS as error:
            raise OmnigentError(MANAGED_CONNECTION_MESSAGE, code=ErrorCode.CONFLICT) from error

        def rule_guard(current: ScheduledTask) -> None:
            if current.prompt != task.prompt or current.user_id != task.user_id:
                raise OmnigentError("The automation changed; retry", code=ErrorCode.CONFLICT)
            if not runtime.may_be_enabled() or not runtime.enabled_for(current.user_id):
                return
            if not runtime.beta_ready():
                raise OmnigentError(MANAGED_CONNECTION_MESSAGE, code=ErrorCode.CONFLICT)
            try:
                with runtime.beta._session("resolve_managed_automation") as session:
                    documents = management_documents(session, [(current.id, current.prompt)])
                    ownership = managed_tasks(
                        session, [(current.id, current.prompt)], documents=documents
                    ).get(current.id)
            except OWNERSHIP_READ_ERRORS as error:
                raise OmnigentError(MANAGED_CONNECTION_MESSAGE, code=ErrorCode.CONFLICT) from error
            payload = documents.get(marker)
            if marker in documents:
                try:
                    if payload is None or payload.get("provider") not in (
                        "jira",
                        "linear",
                        "github",
                        "pagerduty",
                    ):
                        raise ValueError("The connection rule is unreadable")
                    ConnectionRule.from_payload(payload)
                except (KeyError, TypeError, ValueError) as error:
                    raise OmnigentError(
                        MANAGED_CONNECTION_MESSAGE, code=ErrorCode.CONFLICT
                    ) from error
            if ownership is not None:
                problem = (
                    managed_run_problem(ownership, payload, current.id, opted_in)
                    if action == "run"
                    else managed_task_message(ownership)
                )
                if problem is not None:
                    raise OmnigentError(problem, code=ErrorCode.CONFLICT)

        rule_guard(task)
        return rule_guard
    target = factory_target(task.prompt)
    if target is None:
        return None
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled() or not factory.enabled_for(task.user_id):
        return None
    project = factory.project(target[0], refresh_gate=False)
    if project is None or not owns_scheduled_task(task, scheduled_task_owner_id(project.user_id)):
        return None
    opted_in = factory_enabled(project.config)

    def guard(current: ScheduledTask) -> None:
        if factory_target(current.prompt) != target or current.user_id != task.user_id:
            raise OmnigentError("The automation changed; retry", code=ErrorCode.CONFLICT)
        if not factory.may_be_enabled() or not factory.enabled_for(current.user_id):
            return
        if action == "run" and not opted_in:
            raise OmnigentError(WATCHER_SETTINGS_MESSAGE, code=ErrorCode.CONFLICT)
        policy = factory.slack_manager_mutation_problem
        problem = (
            policy(current, target, action) if policy is not None else WATCHER_SETTINGS_MESSAGE
        )
        if problem is not None:
            raise OmnigentError(problem, code=ErrorCode.CONFLICT)

    guard(task)
    return guard
