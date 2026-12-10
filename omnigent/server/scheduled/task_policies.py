"""The policies a scheduled task gives the sessions its runs start.

Each one becomes a session policy under an ID derived from the task, the
session and the policy's name, so a later run of the same task finds the
policy it set and never takes over one the session's owner added.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy.exc import IntegrityError

from omnigent.entities import ScheduledTask
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache

# The session policy a task's cost budget is set under, which no task policy may take.
COST_BUDGET_POLICY_NAME = "__scheduled_task_cost_budget"


class TaskPoliciesNotSet(Exception):
    """A task's policies could not all be set on a session."""


class TaskPolicyConflict(Exception):
    """The session already has a policy by this name that the task did not set."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def task_policy_id(task_id: str, session_id: str, name: str) -> str:
    """The ID of the session policy *task_id* sets on *session_id* under *name*."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"omnigent:scheduled_task_policy:{task_id}:{session_id}:{name}"
    ).hex


def _set_policy(
    policy_store: Any, task_id: str, session_id: str, policy: ScheduledTaskPolicy, continued: bool
) -> None:
    """Create one of the task's policies on the session, or bring an earlier run's up to date."""
    policy_id = task_policy_id(task_id, session_id, policy.name)
    params = None if policy.factory_params is None else dict(policy.factory_params)
    if continued:
        current = policy_store.get(policy_id, session_id)
        if current is not None:
            if (current.name, current.handler, current.factory_params, current.enabled) == (
                policy.name,
                policy.handler,
                params,
                True,
            ):
                return
            # Replaced, since an update cannot clear the arguments. A failed
            # create below fails the run, so it never goes on without the policy.
            policy_store.delete(policy_id, session_id)
    try:
        policy_store.create(
            policy_id=policy_id,
            session_id=session_id,
            name=policy.name,
            type="python",
            handler=policy.handler,
            factory_params=params,
            enabled=True,
        )
    except IntegrityError:
        raise TaskPolicyConflict(policy.name) from None


async def set_task_policies(
    policy_store: Any | None, task: ScheduledTask, session_id: str, *, continued: bool
) -> None:
    """Give *session_id* the task's policies before a run's prompt is sent.

    A task without policies costs nothing here. With ``continued``, the
    session may hold the policies an earlier run set: each is read by its ID
    and rewritten only if the task's copy changed.

    :raises TaskPolicyConflict: The session has a policy by one of the names
        that this task did not set, so the task's policy cannot be added.
    :raises TaskPoliciesNotSet: A policy could not be written, or the server
        has no policy store.
    """
    if not task.policies:
        return
    if policy_store is None:
        raise TaskPoliciesNotSet
    try:
        for policy in task.policies:
            await asyncio.to_thread(
                _set_policy, policy_store, task.id, session_id, policy, continued
            )
    except TaskPolicyConflict:
        raise
    except Exception as exc:
        raise TaskPoliciesNotSet from exc
    finally:
        invalidate_session_policy_specs_cache(session_id)


async def set_launched_session_policies(
    policy_store: Any | None, task: ScheduledTask, session_id: str
) -> None:
    """Give a session launched from one of *task*'s runs the task's policies.

    Such a session is its own root, so it inherits nothing from the run's
    session; its own children inherit from it.

    :raises OmnigentError: The policies could not be set, so the launch must not go on.
    """
    try:
        await set_task_policies(policy_store, task, session_id, continued=False)
    except (TaskPoliciesNotSet, TaskPolicyConflict) as exc:
        raise OmnigentError(
            "Could not give the new session the policies of the automation it was "
            "launched from, so it was not started",
            # Not a 5xx: the create is undone, and callers read a 5xx as unconfirmed.
            code=ErrorCode.CONFLICT,
        ) from exc


async def remove_task_policies(
    policy_store: Any, task_id: str, session_id: str, names: Iterable[str]
) -> None:
    """Delete the policies *task_id* set on *session_id* under *names*.

    Only a policy under the task's own ID is deleted, so one the session's
    owner added under the same name stays.
    """
    removed = False
    try:
        for name in names:
            removed = True
            await asyncio.to_thread(
                policy_store.delete, task_policy_id(task_id, session_id, name), session_id
            )
    finally:
        if removed:
            invalidate_session_policy_specs_cache(session_id)
