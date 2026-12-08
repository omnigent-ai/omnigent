"""Server guards for automations owned by a Factory Slack link."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import factory_settings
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
    "Use Project Settings to pause, resume, repair or unlink it."
)


def manager_mutation_guard(
    request: Request, task: ScheduledTask, action: str
) -> Callable[[ScheduledTask], None] | None:
    """Read the marked task's project once, then guard its binding-owned mutations."""
    target = factory_target(task.prompt)
    if target is None:
        return None
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled() or not factory.enabled_for(task.user_id):
        return None
    project = factory.project(target[0], refresh_gate=False)
    if (
        project is None
        or not owns_scheduled_task(task, scheduled_task_owner_id(project.user_id))
        or factory_settings(project.config).get("enabled") is not True
    ):
        return None

    def guard(current: ScheduledTask) -> None:
        if factory_target(current.prompt) != target or current.user_id != task.user_id:
            raise OmnigentError("The automation changed; retry", code=ErrorCode.CONFLICT)
        if not factory.may_be_enabled() or not factory.enabled_for(current.user_id):
            return
        policy = factory.slack_manager_mutation_problem
        problem = (
            policy(current, target, action) if policy is not None else WATCHER_SETTINGS_MESSAGE
        )
        if problem is not None:
            raise OmnigentError(problem, code=ErrorCode.CONFLICT)

    guard(task)
    return guard


def keep_rollback_manager_paused(
    existing: ScheduledTask, fields: dict[str, Any], *, enabled: bool
) -> None:
    """A rollback edit that drops a marked continuation must not restart its polling."""
    if enabled:
        return
    prompt = fields.get("prompt") if fields.get("prompt") is not None else existing.prompt
    if factory_target(prompt) is None:
        return
    if (
        fields.get("state", existing.state) != "deleted"
        and fields.get("session_id", existing.session_id) is None
    ):
        fields["state"] = "paused"
