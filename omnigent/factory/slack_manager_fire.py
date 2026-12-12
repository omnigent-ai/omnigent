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
    from omnigent.server.scheduled.source_session import (
        MANAGER_CHECKPOINT,
        MANAGER_CHECKPOINT_CLAIM,
    )

    # Each run names only the checkpoint its own binding read carries.
    MANAGER_CHECKPOINT.set(None)
    MANAGER_CHECKPOINT_CLAIM.set(None)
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
    loaded: dict[str, Any] = {}
    problem = await asyncio.to_thread(preflight, tasks, task, target, loaded=loaded)
    if problem is not None:
        _logger.warning("scheduled fire: Slack manager %s did not run: %s", task.id, problem)
        return problem, "factory_slack_binding_unavailable"
    publish_manager_checkpoint(app_state, task, loaded.get("binding"))
    return None


def publish_manager_checkpoint(app_state: Any, task: ScheduledTask, payload: Any) -> None:
    """Name a replaced manager's checkpoint in this run, from the binding preflight read."""
    from omnigent.factory.beta.slack_manager import CHECKPOINT_FIELD, CHECKPOINT_TASK_FIELD
    from omnigent.server.scheduled.source_session import (
        MANAGER_CHECKPOINT,
        MANAGER_CHECKPOINT_CLAIM,
    )

    flags = getattr(app_state, "feature_flags", None)
    if payload is None or flags is None:
        return
    if not flags.enabled(Feature.FACTORY_SLACK_MANAGER_LAZY_START):
        return
    target = factory_target(task.prompt)
    value = payload.get(CHECKPOINT_FIELD)
    if (
        target is None
        or payload.get(CHECKPOINT_TASK_FIELD) != task.id
        or not isinstance(value, str)
    ):
        return
    MANAGER_CHECKPOINT.set(value)
    MANAGER_CHECKPOINT_CLAIM.set((target, task.id))


async def clear_manager_checkpoint_after_send(app_state: Any) -> None:
    """Stop naming the checkpoint once this run's prompt was accepted; a skipped run keeps it."""
    from omnigent.factory.beta.slack_manager import clear_manager_checkpoint
    from omnigent.server.scheduled.source_session import MANAGER_CHECKPOINT_CLAIM

    claim = MANAGER_CHECKPOINT_CLAIM.get()
    factory = getattr(app_state, "factory", None)
    if claim is None or factory is None:
        return
    MANAGER_CHECKPOINT_CLAIM.set(None)
    target, task_id = claim
    try:
        await asyncio.to_thread(clear_manager_checkpoint, factory, target, task_id)
    except Exception:
        # The note repeats on the next run, which the agent's own checkpoint then supersedes.
        _logger.warning(
            "Could not clear the checkpoint of Slack manager %s", task_id, exc_info=True
        )


MAX_FIRST_START_ATTEMPTS = 3


def _lazy_start_factory(app_state: Any) -> Any | None:
    """The factory, when the lazy first-start flag is on; ``None`` costs no read."""
    flags = getattr(app_state, "feature_flags", None)
    factory = getattr(app_state, "factory", None)
    if factory is None or flags is None:
        return None
    if not flags.enabled(Feature.FACTORY_SLACK_MANAGER_LAZY_START):
        return None
    return factory


async def initializing_first_start_retry(app_state: Any, task: ScheduledTask) -> bool:
    """Whether a marked watcher's failed first start may be retried with a fresh session."""
    from omnigent.factory.beta.slack_link import BINDING_KIND
    from omnigent.factory.beta.slack_manager import INITIALIZING_FIELD

    target = factory_target(task.prompt)
    factory = _lazy_start_factory(app_state)
    if target is None or factory is None:
        return False
    doc = await asyncio.to_thread(
        factory.beta.get_doc_after_gate, target[0], BINDING_KIND, target[1]
    )
    return doc is not None and doc.payload.get(INITIALIZING_FIELD) == task.id


async def record_first_start_failure(app_state: Any, task: ScheduledTask, reason: str) -> None:
    """Keep why the marked first start gave up, so the watcher reports it while it waits."""
    from omnigent.factory.beta.slack_link import BINDING_KIND, CLAIM_KIND
    from omnigent.factory.beta.slack_manager import INITIALIZING_FIELD, START_FAILURE_FIELD

    target = factory_target(task.prompt)
    factory = _lazy_start_factory(app_state)
    if target is None or factory is None:
        return
    await asyncio.to_thread(
        factory.beta.update_claim_metadata,
        target[0],
        BINDING_KIND,
        target[1],
        {START_FAILURE_FIELD: {"task_id": task.id, "reason": reason}},
        claim_kind=CLAIM_KIND,
        expected_metadata={INITIALIZING_FIELD: task.id},
    )


async def clear_manager_initializing(app_state: Any, task: ScheduledTask) -> None:
    """Drop the first-start marker once the watcher's first prompt is saved to its session."""
    from omnigent.factory.beta.slack_link import BINDING_KIND, CLAIM_KIND
    from omnigent.factory.beta.slack_manager import INITIALIZING_FIELD, START_FAILURE_FIELD

    target = factory_target(task.prompt)
    factory = _lazy_start_factory(app_state)
    if target is None or factory is None:
        return
    await asyncio.to_thread(
        factory.beta.update_claim_metadata,
        target[0],
        BINDING_KIND,
        target[1],
        {INITIALIZING_FIELD: None, START_FAILURE_FIELD: None},
        claim_kind=CLAIM_KIND,
        expected_metadata={INITIALIZING_FIELD: task.id},
    )


async def is_candidate_fire(app_state: Any, task: ScheduledTask) -> bool:
    """Whether *task* is a Repair replacement; its start attaches a sandbox, with no prompt."""
    from omnigent.factory.beta.slack_link import BINDING_KIND

    target = factory_target(task.prompt)
    factory = getattr(app_state, "factory", None)
    if target is None or factory is None:
        return False
    doc = await asyncio.to_thread(
        factory.beta.get_doc_after_gate, target[0], BINDING_KIND, target[1]
    )
    return doc is not None and doc.payload.get("manager_candidate_task_id") == task.id


async def adopt_replacement(app_state: Any, task: ScheduledTask) -> bool:
    """Swap a bound replacement in as the link's watcher; ``False`` if it was removed instead."""
    from omnigent.factory.beta.slack_manager import adopt_candidate

    target = factory_target(task.prompt)
    factory = getattr(app_state, "factory", None)
    if target is None or factory is None:
        return False
    return await asyncio.to_thread(adopt_candidate, factory, target[0], target[1], task.id)


async def retire_failed_candidate(app_state: Any, task: ScheduledTask, reason: str) -> bool:
    """Remove a replacement that gave up; ``False`` when *task* is not a replacement."""
    from omnigent.factory.beta.slack_manager import give_up_candidate

    target = factory_target(task.prompt)
    factory = getattr(app_state, "factory", None)
    if target is None or factory is None:
        return False
    return await asyncio.to_thread(
        give_up_candidate, factory, target[0], target[1], task.id, reason
    )
