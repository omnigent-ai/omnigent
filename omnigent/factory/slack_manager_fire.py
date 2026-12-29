"""Factory manager polling policy, separate from ordinary scheduled-task dispatch."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.slack_trigger import factory_target, is_rule_watcher
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project, ScheduledTask
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)


def manager_poll_held(app_state: Any, task: ScheduledTask) -> bool:
    """Whether a saved manager's poll can't run because Factory is off. Runs no query."""
    if factory_target(task.prompt) is None:
        return False
    factory = getattr(app_state, "factory", None)
    return factory is None or not factory.may_be_enabled() or not factory.enabled_for(task.user_id)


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


# Whether this run's preflight read found the watcher marked as its link's first start.
PREFLIGHT_MARKED: ContextVar[bool | None] = ContextVar("manager_preflight_marked", default=None)
# The session this run's preflight read and checked, which nothing writes before the fire uses it.
PREFLIGHT_SESSION: ContextVar[Conversation | None] = ContextVar("manager_session", default=None)
RULE_WATCHER_BUSY = "This watcher's last run is still going; this run was skipped."


@contextmanager
def preflight_session_scope() -> Iterator[None]:
    """Keep the session a fire's preflight reads to that fire, cleared when it ends."""
    token = PREFLIGHT_SESSION.set(None)
    try:
        yield
    finally:
        PREFLIGHT_SESSION.reset(token)


async def manager_fire_preflight(
    app_state: Any,
    tasks: ScheduledTaskStore,
    task: ScheduledTask,
    check: Callable[[], Awaitable[None]],
) -> tuple[Project | None, tuple[str, str] | None]:
    """Return the validated target project or a skip reason. Ordinary tasks need no query."""
    from omnigent.server.scheduled.source_session import (
        MANAGER_CHECKPOINT,
        MANAGER_CHECKPOINT_CLAIM,
        MANAGER_RECOVERY,
    )

    # Each run names only the checkpoint and record its own binding read carries.
    MANAGER_CHECKPOINT.set(None)
    MANAGER_CHECKPOINT_CLAIM.set(None)
    MANAGER_RECOVERY.set(None)
    PREFLIGHT_MARKED.set(None)
    target = factory_target(task.prompt)
    if target is None:
        return None, None
    if manager_poll_held(app_state, task):
        return None, ("Factory is disabled; this run was skipped.", "factory_disabled")
    factory = app_state.factory
    rule = is_rule_watcher(task.prompt)
    code = "factory_rule_watcher_unavailable" if rule else "factory_slack_binding_unavailable"
    project = await asyncio.to_thread(factory.project, target[0], refresh_gate=False)
    if (
        project is None
        or not owns_scheduled_task(task, scheduled_task_owner_id(project.user_id))
        or not factory_enabled(project.config)
    ):
        what = "connection rule" if rule else "Slack link"
        return None, (f"The {what} or project is unavailable.", code)
    preflight = factory.slack_manager_preflight
    if preflight is None:
        return None, (
            "Slack manager preparation is unavailable.",
            "factory_slack_binding_unavailable",
        )
    await check()
    loaded: dict[str, Any] = {}
    problem = await asyncio.to_thread(preflight, tasks, task, target, loaded=loaded)
    if problem is not None:
        manager = "Rule watcher" if rule else "Slack manager"
        _logger.warning("scheduled fire: %s %s did not run: %s", manager, task.id, problem)
        if problem == RULE_WATCHER_BUSY:
            code = "factory_rule_watcher_busy"
        return None, (problem, code)
    publish_manager_checkpoint(app_state, task, loaded.get("binding"))
    PREFLIGHT_SESSION.set(loaded.get("session"))
    return project, None


def publish_manager_checkpoint(app_state: Any, task: ScheduledTask, payload: Any) -> None:
    """Name a replaced manager's checkpoint, or its saved record, from the preflight read."""
    from omnigent.factory.beta.slack_manager import CHECKPOINT_FIELD, CHECKPOINT_TASK_FIELD
    from omnigent.factory.beta.slack_recovery import RECOVERY_FIELD, recovery_note
    from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD
    from omnigent.server.scheduled.source_session import (
        MANAGER_CHECKPOINT,
        MANAGER_CHECKPOINT_CLAIM,
        MANAGER_RECOVERY,
    )

    del app_state
    if payload is None:
        return
    PREFLIGHT_MARKED.set(payload.get(INITIALIZING_FIELD) == task.id)
    record = payload.get(RECOVERY_FIELD)
    if payload.get(INITIALIZING_FIELD) == task.id and isinstance(record, dict):
        # Carried until this start binds, so a retried start carries it too.
        MANAGER_RECOVERY.set(recovery_note(record))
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
    from omnigent.server.scheduled.source_session import MANAGER_CHECKPOINT_CLAIM

    claim = MANAGER_CHECKPOINT_CLAIM.get()
    factory = getattr(app_state, "factory", None)
    clear = factory.slack_manager_clear_checkpoint if factory is not None else None
    if claim is None or clear is None:
        return
    MANAGER_CHECKPOINT_CLAIM.set(None)
    target, task_id = claim
    try:
        await asyncio.to_thread(clear, target, task_id)
    except Exception:
        # The note repeats on the next run, which the agent's own checkpoint then supersedes.
        _logger.warning(
            "Could not clear the checkpoint of Slack manager %s", task_id, exc_info=True
        )


MAX_FIRST_START_ATTEMPTS = 3


def manager_factory(app_state: Any, task: ScheduledTask) -> Any | None:
    """The factory, for a Slack manager whose owner has Factory on; ``None`` costs no read."""
    factory = getattr(app_state, "factory", None)
    if (
        factory is None
        or factory_target(task.prompt) is None
        or not factory.may_be_enabled()
        or not factory.enabled_for(task.user_id)
    ):
        return None
    return factory


def _marker_target(task: ScheduledTask) -> tuple[str, str] | None:
    """The Slack link whose first-start marker *task* reads; a rule's watcher has none."""
    return None if is_rule_watcher(task.prompt) else factory_target(task.prompt)


async def initializing_first_start_retry(
    app_state: Any, task: ScheduledTask, *, preflight: bool = False
) -> bool:
    """Whether a marked watcher's failed first start may be retried with a fresh session.

    *preflight* reuses this run's preflight read of the marker instead of reading it again.
    """
    target = _marker_target(task)
    factory = manager_factory(app_state, task)
    if target is None or factory is None or factory.slack_manager_first_start is None:
        return False
    marked = PREFLIGHT_MARKED.get() if preflight else None
    if marked is None:
        marked = await asyncio.to_thread(factory.slack_manager_first_start, target, task.id)
    if not marked:
        return False
    # A marker can outlive a start that bound; a session that ever ran is never discarded.
    if task.session_id is not None and await asyncio.to_thread(_session_started, factory, task):
        await clear_manager_initializing(app_state, task)
        return False
    return True


def _session_started(factory: Any, task: ScheduledTask) -> bool:
    """An item besides a failed launch's own notices, a few per launch; a full page counts."""
    page = factory.conversation_store.list_items(task.session_id, limit=5)
    return page.has_more or not all(_launch_failed_notice(item) for item in page.data)


def _launch_failed_notice(item: Any) -> bool:
    """``startup_launch_failed`` or ``_<runner id>``; a withdrawn move may have run."""
    response = item.response_id if item.type == "error" else ""
    return response.startswith("startup_launch_") and response != "startup_launch_withdrawn"


async def record_first_start_failure(app_state: Any, task: ScheduledTask, reason: str) -> None:
    """Keep why the marked first start gave up, so the watcher reports it while it waits."""
    from omnigent.factory.beta.watcher_health import START_FAILURE_FIELD

    target = _marker_target(task)
    factory = manager_factory(app_state, task)
    if target is None or factory is None or factory.slack_manager_first_start is None:
        return
    failure = {START_FAILURE_FIELD: {"task_id": task.id, "reason": reason}}
    await asyncio.to_thread(factory.slack_manager_first_start, target, task.id, failure)


async def clear_manager_initializing(app_state: Any, task: ScheduledTask) -> None:
    """Drop the first-start marker once the first prompt is accepted; a record stays."""
    from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD, START_FAILURE_FIELD

    target = _marker_target(task)
    factory = manager_factory(app_state, task)
    if target is None or factory is None or factory.slack_manager_first_start is None:
        return
    cleared = {INITIALIZING_FIELD: None, START_FAILURE_FIELD: None}
    try:
        await asyncio.to_thread(factory.slack_manager_first_start, target, task.id, cleared)
    except Exception:
        # The next poll clears a stale marker once the session has run.
        _logger.warning("Could not clear Slack manager %s's start marker", task.id, exc_info=True)
