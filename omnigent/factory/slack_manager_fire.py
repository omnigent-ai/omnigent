"""Factory manager polling policy, separate from ordinary scheduled-task dispatch."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.managed_tasks import (
    WatcherTarget,
    connection_label,
    target_provider,
    watcher_target,
)
from omnigent.factory.project_settings import factory_enabled
from omnigent.server.routes.scheduled_task_permissions import owns_scheduled_task

if TYPE_CHECKING:
    from omnigent.entities import Project, ScheduledTask
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)


def _watcher_event(
    name: str, task: ScheduledTask, target: WatcherTarget, **attrs: str
) -> dict[str, object]:
    """A watcher's debug event, with ids and enums only."""
    return debug_event(
        name,
        project_id=target.project_id,
        connection_kind=target.kind,
        connection_id=target.connection_id,
        provider=target_provider(target).source,
        task_id=task.id,
        **attrs,
    )


def manager_poll_held(app_state: Any, task: ScheduledTask) -> bool:
    """Whether a saved manager's poll can't run because Factory is off. Runs no query."""
    if watcher_target(task.prompt) is None:
        return False
    factory = getattr(app_state, "factory", None)
    return factory is None or not factory.may_be_enabled() or not factory.enabled_for(task.user_id)


async def skip_disabled_manager_fire(
    app_state: Any, task: ScheduledTask, finish: Callable[..., Awaitable[None]]
) -> bool:
    """Hold a saved manager before even the ordinary owner lookup during rollback."""
    if watcher_target(task.prompt) is None:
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
        MANAGER_RULE_NOTE,
    )

    # Each run names only the checkpoint, record and rule note its own binding read carries.
    MANAGER_CHECKPOINT.set(None)
    MANAGER_CHECKPOINT_CLAIM.set(None)
    MANAGER_RECOVERY.set(None)
    MANAGER_RULE_NOTE.set(None)
    PREFLIGHT_MARKED.set(None)
    target = watcher_target(task.prompt)
    if target is None:
        return None, None
    if manager_poll_held(app_state, task):
        return None, ("Factory is disabled; this run was skipped.", "factory_disabled")
    from omnigent.factory.beta.connection_rules import connection_owner
    from omnigent.factory.beta.watcher_ownership import watcher_owned
    from omnigent.factory.team import project_team

    factory, provider = app_state.factory, target_provider(target)
    project = await asyncio.to_thread(factory.project, target.project_id, refresh_gate=False)
    refusal = (
        f"The {connection_label(provider)} or project is unavailable.",
        "factory_slack_binding_unavailable",
    )
    # Off for the project's owner means no beta read, whoever owns the task.
    if (
        project is None
        or not factory_enabled(project.config)
        or not factory.enabled_for(project.user_id)
    ):
        return None, refusal
    team = await asyncio.to_thread(project_team, factory, project)
    project_owned = owns_scheduled_task(task, connection_owner(project, team))
    preflight = factory.slack_manager_preflight
    if preflight is None:
        return None, (
            f"{provider.name} watcher preparation is unavailable.",
            "factory_slack_binding_unavailable",
        )
    if not factory.beta_ready():
        # Only the project's owner may learn that its storage isn't ready.
        if not project_owned:
            return None, refusal
        raise OmnigentError(
            f"{provider.name} watcher storage is temporarily unavailable", code=ErrorCode.CONFLICT
        )
    # Resolving factory.beta can wait on a lock worker threads hold, so it runs off the loop too.
    doc = await asyncio.to_thread(
        lambda: factory.beta.get_doc_after_gate(project.id, target.kind, target.connection_id)
    )
    payload = doc.payload if doc is not None else None
    # Another account's watcher is refused unpaused; a missing connection's watcher is paused.
    linked = payload if payload is not None and payload.get("v") == 1 else None
    if not (project_owned if linked is None else watcher_owned(provider, linked, task)):
        return None, refusal
    await check()
    problem = await asyncio.to_thread(preflight, tasks, task, target, binding=payload)
    if problem is not None:
        code = "factory_slack_binding_unavailable"
        _logger.warning(
            "scheduled fire: watcher %s did not run: %s",
            task.id,
            problem,
            extra=_watcher_event("factory_watcher_fire_skipped", task, target, error_code=code),
        )
        return None, (problem, code)
    publish_manager_checkpoint(app_state, task, payload)
    return project, None


def publish_manager_checkpoint(app_state: Any, task: ScheduledTask, payload: Any) -> None:
    """Name a replaced manager's checkpoint, or its saved record, and a rule's note, from the
    preflight read."""
    from omnigent.factory.beta.connection_rules import (
        ConnectionRuleUnreadableError,
        read_connection_rule,
    )
    from omnigent.factory.beta.repair_checkpoint import CHECKPOINT_FIELD, CHECKPOINT_TASK_FIELD
    from omnigent.factory.beta.slack_recovery import RECOVERY_FIELD, recovery_note
    from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD, watch_status
    from omnigent.factory.beta.watcher_prompt import rule_run_note
    from omnigent.server.scheduled.source_session import (
        MANAGER_CHECKPOINT,
        MANAGER_CHECKPOINT_CLAIM,
        MANAGER_RECOVERY,
        MANAGER_RULE_NOTE,
    )

    del app_state
    if payload is None:
        return
    PREFLIGHT_MARKED.set(payload.get(INITIALIZING_FIELD) == task.id)
    record = payload.get(RECOVERY_FIELD)
    if payload.get(INITIALIZING_FIELD) == task.id and isinstance(record, dict):
        # Carried until this start binds, so a retried start carries it too.
        MANAGER_RECOVERY.set(recovery_note(record))
    target = watcher_target(task.prompt)
    if target is not None and target.kind == "connection_rule":
        reported = watch_status(payload, task) or "ok"
        try:
            MANAGER_RULE_NOTE.set(rule_run_note(read_connection_rule(payload), reported))
        except ConnectionRuleUnreadableError:
            # Every forward of an unreadable rule is refused, with or without its note.
            _logger.warning("Watcher %s's rule can't be read for its run note", task.id)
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
        _logger.warning("Could not clear the checkpoint of watcher %s", task_id, exc_info=True)


MAX_FIRST_START_ATTEMPTS = 3


def exhausted_first_start(store: ScheduledTaskStore, task: ScheduledTask) -> str | None:
    """The last failure of a first start out of attempts; None while it may try again."""
    failed = store.list_failed_runs(task.id, limit=MAX_FIRST_START_ATTEMPTS + 1)
    if len(failed) < MAX_FIRST_START_ATTEMPTS:
        return None
    return failed[0].error or "the sandbox did not start"


def manager_factory(app_state: Any, task: ScheduledTask) -> Any | None:
    """The factory, for a watcher whose owner has Factory on; ``None`` costs no read."""
    factory = getattr(app_state, "factory", None)
    if (
        factory is None
        or watcher_target(task.prompt) is None
        or not factory.may_be_enabled()
        or not factory.enabled_for(task.user_id)
    ):
        return None
    return factory


async def initializing_first_start_retry(
    app_state: Any, task: ScheduledTask, *, preflight: bool = False
) -> bool:
    """Whether a marked watcher's failed first start may be retried with a fresh session.

    *preflight* reuses this run's preflight read of the marker instead of reading it again.
    """
    target = watcher_target(task.prompt)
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

    target = watcher_target(task.prompt)
    factory = manager_factory(app_state, task)
    if target is None or factory is None or factory.slack_manager_first_start is None:
        return
    failure = {START_FAILURE_FIELD: {"task_id": task.id, "reason": reason}}
    await asyncio.to_thread(factory.slack_manager_first_start, target, task.id, failure)
    _logger.info(
        "Watcher %s's first start gave up",
        task.id,
        extra=_watcher_event("factory_watcher_start_failed", task, target),
    )


async def clear_manager_initializing(app_state: Any, task: ScheduledTask) -> None:
    """Drop the first-start marker once the first prompt is accepted; a record stays."""
    from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD, START_FAILURE_FIELD

    target = watcher_target(task.prompt)
    factory = manager_factory(app_state, task)
    if target is None or factory is None or factory.slack_manager_first_start is None:
        return
    cleared = {INITIALIZING_FIELD: None, START_FAILURE_FIELD: None}
    try:
        await asyncio.to_thread(factory.slack_manager_first_start, target, task.id, cleared)
    except Exception:
        # The next poll clears a stale marker once the session has run.
        _logger.warning("Could not clear watcher %s's start marker", task.id, exc_info=True)
