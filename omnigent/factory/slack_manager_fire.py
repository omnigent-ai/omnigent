"""Factory manager polling policy, separate from ordinary scheduled-task dispatch."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.slack_trigger import factory_target
from omnigent.server.feature_flags import Feature
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTask
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)


async def skip_disabled_manager_fire(
    app_state: Any, task: ScheduledTask, finish: Callable[..., Awaitable[None]]
) -> bool:
    """Hold a saved manager before even the ordinary owner lookup during rollback."""
    if factory_target(task.prompt) is None:
        return False
    factory = getattr(app_state, "factory", None)
    if factory is not None and factory.may_be_enabled():
        return False
    await finish(
        "skipped",
        error="Factory is disabled; this run was skipped.",
        error_code="factory_disabled",
    )
    return True


async def manager_fire_problem(
    app_state: Any,
    tasks: ScheduledTaskStore,
    task: ScheduledTask,
    check: Callable[[], Awaitable[None]],
) -> tuple[str, str] | None:
    """Ordinary tasks return without a query; disabled marked managers stay inert."""
    target = factory_target(task.prompt)
    if target is None:
        return None
    factory = getattr(app_state, "factory", None)
    if factory is None or not factory.may_be_enabled() or not factory.enabled_for(task.user_id):
        return "Factory is disabled; this run was skipped.", "factory_disabled"
    project = await asyncio.to_thread(factory.project, target[0], refresh_gate=False)
    if (
        project is None
        or not owns_scheduled_task(task, scheduled_task_owner_id(project.user_id))
        or not factory_enabled(project.config)
    ):
        return "The Slack link or project is unavailable.", "factory_slack_binding_unavailable"
    preflight = factory.slack_manager_preflight
    if preflight is None:
        return "Slack manager preparation is unavailable.", "factory_slack_binding_unavailable"
    await check()
    problem = await asyncio.to_thread(preflight, tasks, task, target)
    if problem is not None:
        _logger.warning("scheduled fire: Slack manager %s did not run: %s", task.id, problem)
        return problem, "factory_slack_binding_unavailable"
    return None


async def load_manager_checkpoint(app_state: Any, task: ScheduledTask) -> None:
    """Name a replaced manager's checkpoint in this run's prompt; flag-off reads nothing."""
    from omnigent.factory.beta.slack_manager import consume_manager_checkpoint
    from omnigent.server.scheduled.source_session import MANAGER_CHECKPOINT

    target = factory_target(task.prompt)
    flags = getattr(app_state, "feature_flags", None)
    factory = getattr(app_state, "factory", None)
    checkpoint = None
    if (
        target is not None
        and factory is not None
        and flags is not None
        and flags.enabled(Feature.FACTORY_SLACK_MANAGER_LAZY_START)
    ):
        checkpoint = await asyncio.to_thread(consume_manager_checkpoint, factory, target, task.id)
    MANAGER_CHECKPOINT.set(checkpoint)
