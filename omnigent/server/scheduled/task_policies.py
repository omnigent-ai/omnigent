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
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.exc import IntegrityError

from omnigent.entities import Conversation, ScheduledTask
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_CLEARED,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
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


@dataclass(frozen=True)
class LaunchTree:
    """The automation run tree a launching session is in.

    :param root: The tree's root session.
    :param task_id: The automation the root's labels name.
    :param task: That automation's row, deleted or not; ``None`` once it is gone.
    :param via: Which of the root's labels named it: a run's session (``"origin"``),
        a session launched from one (``"launch"``), or a session the automation
        only keeps policies on, such as one its owner picked for it to continue
        (``"policies"``).
    """

    root: Conversation
    task_id: str
    task: ScheduledTask | None
    via: Literal["launch", "origin", "policies"]


def resolve_launch_tree(
    source: Conversation, *, conversation_store: Any, scheduled_task_store: Any | None
) -> LaunchTree | None:
    """Find the automation whose run's session tree *source* is in.

    Reads the root, unless *source* is one, and then the automation: at most two
    primary-key reads, and none for a root that names no automation. Blocking.

    A store that fails raises, so a caller that must not take a failed lookup
    for "no automation" can tell them apart.

    :returns: ``None`` when the root names no automation, or names one whose
        tree it does not head (a fork keeps the origin label but not the run's).
    """
    root = (
        source
        if source.root_conversation_id == source.id
        else conversation_store.get_conversation(source.root_conversation_id)
    )
    if root is None:
        raise LookupError(f"session {source.id} has no root session")
    via: Literal["launch", "origin", "policies"]
    kept_by = root.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY)
    if task_id := root.labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY):
        via = "launch"
    elif task_id := root.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY):
        via = "origin"
    elif kept_by and kept_by != SCHEDULED_TASK_POLICIES_CLEARED:
        task_id, via = kept_by, "policies"
    else:
        return None
    task = scheduled_task_store.get(task_id) if scheduled_task_store is not None else None
    if via == "origin" and not (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY in root.labels
        or kept_by == task_id
        or (task is not None and task.continues_session and task.session_id == root.id)
    ):
        return None
    return LaunchTree(root=root, task_id=task_id, task=task, via=via)


def launch_policies(tree: LaunchTree, policy_store: Any | None) -> tuple[ScheduledTaskPolicy, ...]:
    """The policies a session launched from *tree* must be given.

    The automation's own while its row exists, deleted or not. Once the row is
    gone they are the ones it left on the tree's root session, so a run that
    outlives its automation still hands its policies on. That root is read only
    when its label says the automation set policies on it, so a tree whose
    automation never had any costs no policy read. Blocking; a store that fails
    raises.
    """
    if tree.task is not None:
        return tree.task.policies
    if tree.root.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY) != tree.task_id:
        return ()
    if policy_store is None:
        raise TaskPoliciesNotSet
    root_id = tree.root.id
    return tuple(
        ScheduledTaskPolicy(
            name=policy.name, handler=policy.handler, factory_params=policy.factory_params
        )
        for policy in policy_store.list_managed(
            root_id,
            manages=lambda policy_id, name: (
                policy_id == task_policy_id(tree.task_id, root_id, name)
            ),
        )
    )


async def set_launched_session_policies(
    tree: LaunchTree | Exception | None,
    session_id: str,
    *,
    conversation_store: Any,
    policy_store: Any | None,
) -> None:
    """Give a session launched from an automation run's tree that automation's policies.

    Such a session is its own root, so it inherits nothing from the run's
    session; its own children inherit from it. It is labelled with the
    automation first, whether or not the launch is shared with the automation's
    grantees, so a session it launches in turn is given the policies too.

    :param tree: What :func:`resolve_launch_tree` found for the launching
        session, or the error it raised.
    :raises OmnigentError: The policies could not be found out or set, so the
        launch must not go on.
    """
    if tree is None:
        return
    try:
        if isinstance(tree, Exception):
            raise tree
        policies = await asyncio.to_thread(launch_policies, tree, policy_store)
        if policies:
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {SCHEDULED_TASK_POLICIES_LABEL_KEY: tree.task_id},
            )
            await sync_task_policies(policy_store, tree.task_id, policies, session_id)
    except Exception as exc:
        raise OmnigentError(
            "Could not give the new session the policies of the automation it was "
            "launched from, so it was not started",
            # Not a 5xx: the create is undone, and callers read a 5xx as unconfirmed.
            code=ErrorCode.CONFLICT,
        ) from exc
