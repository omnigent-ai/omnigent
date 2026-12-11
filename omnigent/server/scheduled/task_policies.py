"""The policies a scheduled task gives the sessions its runs start.

Each one becomes a session policy under an ID derived from the task, the
session and the policy's name, so the task finds the policies it set again and
never takes over one the session's owner added. A session's task policies are
brought up to date in one store transaction, so a failed write leaves the
policies it had.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy.exc import IntegrityError

from omnigent.entities import Conversation, ScheduledTask
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)
from omnigent.stores.policy_store import ManagedSessionPolicy

# The session policy a task's cost budget is set under, which no task policy may take.
COST_BUDGET_POLICY_NAME = "__scheduled_task_cost_budget"


class TaskPoliciesNotSet(Exception):
    """A task's policies could not be set on a session."""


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


async def sync_task_policies(
    policy_store: Any | None,
    task_id: str,
    policies: Sequence[ScheduledTaskPolicy],
    session_id: str,
) -> None:
    """Make the policies *task_id* keeps on *session_id* exactly *policies*.

    One read of the session's policies, then one transaction that adds the
    missing ones, rewrites the ones that differ (one the owner disabled is
    enabled again) and deletes the ones the task set earlier and no longer has.
    Nothing is written when the session is already up to date.

    :raises TaskPolicyConflict: The session has a policy by one of the names
        that this task did not set. Nothing is written.
    :raises TaskPoliciesNotSet: The write failed, or the server has no policy
        store that can do it. The session keeps the policies it had.
    """
    if policy_store is None:
        raise TaskPoliciesNotSet
    wanted = [
        ManagedSessionPolicy(
            policy_id=task_policy_id(task_id, session_id, policy.name),
            name=policy.name,
            handler=policy.handler,
            factory_params=(
                None if policy.factory_params is None else dict(policy.factory_params)
            ),
        )
        for policy in policies
    ]

    def manages(policy_id: str, name: str) -> bool:
        return policy_id == task_policy_id(task_id, session_id, name)

    try:
        changed = await asyncio.to_thread(
            policy_store.sync_managed, session_id, wanted, manages=manages
        )
    except IntegrityError as exc:
        params = exc.params if isinstance(exc.params, dict) else {}
        raise TaskPolicyConflict(str(params.get("name", ""))) from None
    except Exception as exc:
        raise TaskPoliciesNotSet from exc
    if changed:
        invalidate_session_policy_specs_cache(session_id)


def _heads_run_tree(root: Conversation, task: ScheduledTask | None) -> bool:
    """Whether *root* heads an automation run's session tree, as launch sharing defines one."""
    if root.labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY):
        return True
    if SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY in root.labels:
        return True
    return task is not None and task.continues_session and task.session_id == root.id


def launch_policies(
    source: Conversation,
    *,
    conversation_store: Any,
    scheduled_task_store: Any | None,
    policy_store: Any | None,
) -> tuple[str, tuple[ScheduledTaskPolicy, ...]] | None:
    """The automation and policies a session launched from *source* must be given.

    ``None`` when *source* is in no automation run's session tree. The policies
    are the automation's own while its row exists, deleted or not. Once the row
    is gone they are the ones it left on the tree's root session, so a run that
    outlives its automation still hands its policies on. Blocking.

    A store that fails raises: a launch that cannot learn its policies must not
    be taken for one that has none.
    """
    root = (
        source
        if source.root_conversation_id == source.id
        else conversation_store.get_conversation(source.root_conversation_id)
    )
    if root is None:
        raise LookupError(f"session {source.id} has no root session")
    task_id = root.labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY) or root.labels.get(
        SCHEDULED_TASK_ORIGIN_LABEL_KEY
    )
    if not task_id:
        return None
    task = scheduled_task_store.get(task_id) if scheduled_task_store is not None else None
    if not _heads_run_tree(root, task):
        return None
    if task is not None:
        return task_id, task.policies
    if policy_store is None:
        return task_id, ()
    return task_id, tuple(
        ScheduledTaskPolicy(
            name=policy.name, handler=policy.handler, factory_params=policy.factory_params
        )
        for policy in policy_store.list_for_session(root.id)
        if policy.id == task_policy_id(task_id, root.id, policy.name)
    )


async def set_launched_session_policies(
    source: Conversation,
    session_id: str,
    *,
    conversation_store: Any,
    scheduled_task_store: Any | None,
    policy_store: Any | None,
) -> None:
    """Give a session launched from an automation run's tree that automation's policies.

    Such a session is its own root, so it inherits nothing from the run's
    session; its own children inherit from it. A session launched outside any
    run tree costs no store work here beyond what finding that out takes.

    :raises OmnigentError: The policies could not be found out or set, so the
        launch must not go on.
    """
    try:
        found = await asyncio.to_thread(
            launch_policies,
            source,
            conversation_store=conversation_store,
            scheduled_task_store=scheduled_task_store,
            policy_store=policy_store,
        )
        if found is not None and found[1]:
            await sync_task_policies(policy_store, found[0], found[1], session_id)
    except Exception as exc:
        raise OmnigentError(
            "Could not give the new session the policies of the automation it was "
            "launched from, so it was not started",
            # Not a 5xx: the create is undone, and callers read a 5xx as unconfirmed.
            code=ErrorCode.CONFLICT,
        ) from exc
