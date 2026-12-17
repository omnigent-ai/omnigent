"""The policies a scheduled task gives the sessions its runs start.

Each one becomes a session policy under an ID derived from the task, the
session and the policy's name, so the task finds the policies it set again and
never takes over one the session's owner added. A session's task policies are
brought up to date in one store transaction, so a failed write leaves the
policies it had.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.entities import Conversation, ScheduledTask
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_CLEARED,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
)
from omnigent.stores.policy_store import ManagedSessionPolicy, SessionPolicyNameConflict

_logger = logging.getLogger(__name__)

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


def _write_task_policies(
    policy_store: Any,
    task_id: str,
    policies: Sequence[ScheduledTaskPolicy],
    session_id: str,
) -> None:
    """Make the policies *task_id* keeps on *session_id* exactly *policies*. Blocking.

    :raises SessionPolicyNameConflict: The session has a policy by one of the
        names that this task did not set. Nothing is written.
    """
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

    if policy_store.sync_managed(session_id, wanted, manages=manages):
        invalidate_session_policy_specs_cache(session_id)


def _kept_task_policies(
    policy_store: Any, task_id: str, session_id: str
) -> tuple[ScheduledTaskPolicy, ...]:
    """The policies *task_id* keeps on *session_id* now. Blocking."""
    return tuple(
        ScheduledTaskPolicy(
            name=policy.name, handler=policy.handler, factory_params=policy.factory_params
        )
        for policy in policy_store.list_managed(
            session_id,
            manages=lambda policy_id, name: policy_id == task_policy_id(task_id, session_id, name),
        )
    )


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
    try:
        # Joined: a cancelled caller waits for the write and its cache eviction, so a
        # later sync of newer policies cannot be overwritten by this one.
        await to_thread_joined(_write_task_policies, policy_store, task_id, policies, session_id)
    except SessionPolicyNameConflict as exc:
        raise TaskPolicyConflict(exc.name) from None
    except Exception as exc:
        raise TaskPoliciesNotSet from exc


def release_policies_label(conversation_store: Any, session_id: str, task_id: str) -> bool:
    """Record that *task_id* keeps no policies on the session any more. Blocking.

    One conditional write: an automation that took the label over since keeps it,
    so its policies still pass to the sessions launched from this one.

    :returns: Whether the label still named *task_id* and was cleared.
    """
    return bool(
        conversation_store.replace_label_if(
            session_id,
            SCHEDULED_TASK_POLICIES_LABEL_KEY,
            expected=task_id,
            value=SCHEDULED_TASK_POLICIES_CLEARED,
        )
    )


async def keep_task_policies_on_session(
    conversation_store: Any,
    policy_store: Any | None,
    task_id: str,
    policies: Sequence[ScheduledTaskPolicy],
    session_id: str,
    *,
    held_by: str | None,
) -> None:
    """Make *policies* what *task_id* keeps on a session, and its label say so.

    The label passes the policies on to the sessions launched from this one, so
    it only ever names an automation whose policies the session already has. A
    task taking the label writes its policies first and takes the label after,
    in one conditional write from *held_by*; until then launches follow whoever
    held it. When the label cannot be taken, the task's policies go back to what
    they were. The whole takeover runs to its end even when the caller is
    cancelled. With no policies left, the label comes off last.

    :param held_by: The label's value the caller read for the session: the
        automation that keeps policies on it, the cleared marker, or ``None``.
    :raises TaskPolicyConflict: See :func:`sync_task_policies`.
    :raises TaskPoliciesNotSet: The policies could not be set, or the label
        changed since the caller read it.
    """
    if not policies or held_by == task_id:
        await sync_task_policies(policy_store, task_id, policies, session_id)
        if not policies:
            await asyncio.to_thread(
                release_policies_label, conversation_store, session_id, task_id
            )
        return
    if policy_store is None:
        raise TaskPoliciesNotSet

    def take_over() -> bool:
        before = _kept_task_policies(policy_store, task_id, session_id)
        _write_task_policies(policy_store, task_id, policies, session_id)
        try:
            taken = bool(
                conversation_store.replace_label_if(
                    session_id,
                    SCHEDULED_TASK_POLICIES_LABEL_KEY,
                    expected=held_by,
                    value=task_id,
                )
            )
        except Exception:
            _write_task_policies(policy_store, task_id, before, session_id)
            raise
        if not taken:
            _write_task_policies(policy_store, task_id, before, session_id)
        return taken

    try:
        taken = await to_thread_joined(take_over)
    except SessionPolicyNameConflict as exc:
        raise TaskPolicyConflict(exc.name) from None
    except Exception as exc:
        raise TaskPoliciesNotSet from exc
    if not taken:
        raise TaskPoliciesNotSet


class AutomationPoliciesDisabled(Exception):
    """The automation policies feature is off, so guarded work must not start."""


@dataclass(frozen=True)
class LaunchTree:
    """What a launching session's root says about automations.

    Two separate facts. Which automation's run the tree belongs to decides who a
    launch is shared with. Which automation keeps policies on the root decides
    the policies a launch is given; a session one automation started and another
    now continues with policies has both, naming different automations.

    :param root: The tree's root session.
    :param run_task_id: The automation whose run tree the root heads, if any.
    :param run_task: That automation's row, deleted or not; ``None`` once it is gone.
    :param via: Which label named it: a run's session (``"origin"``) or a session
        launched from one (``"launch"``).
    :param policy_task_id: The automation that keeps policies on the root, if any.
    :param policy_task: That automation's row, deleted or not; ``None`` once it
        is gone, or when the lookup was told not to read it.
    """

    root: Conversation
    run_task_id: str | None = None
    run_task: ScheduledTask | None = None
    via: Literal["launch", "origin"] | None = None
    policy_task_id: str | None = None
    policy_task: ScheduledTask | None = None


def resolve_launch_tree(
    source: Conversation,
    *,
    conversation_store: Any,
    scheduled_task_store: Any | None,
    read_policy_task: bool = True,
    root: Conversation | None = None,
) -> LaunchTree | None:
    """Find the automations a launch from *source* depends on.

    Reads the root, unless *source* is one or the caller passes the one it already
    read, and then each automation its labels name: at most three primary-key
    reads, and none for a root that names no automation. Blocking.

    Raises when the root, or the automation that keeps policies on it, cannot
    be read, so a caller that must not take a failed lookup for "no policies"
    can tell them apart. A run's automation that cannot be read only leaves the
    launch unshared, unless it is also the one that keeps the policies.

    :param read_policy_task: ``False`` skips reading the automation that keeps
        policies on the root, for a caller that will refuse the launch anyway.
    :param root: *source*'s root with all its labels, when the request already read
        it. Another session, or ``None``, is ignored and the root is read.
    :returns: ``None`` when the root names no automation. A fork names none: it
        drops the run's labels and the policies label.
    """
    if source.root_conversation_id == source.id:
        root = source
    elif root is None or root.id != source.root_conversation_id:
        root = conversation_store.get_conversation(source.root_conversation_id)
    if root is None:
        raise LookupError(f"session {source.id} has no root session")

    def read(task_id: str) -> ScheduledTask | None:
        return scheduled_task_store.get(task_id) if scheduled_task_store is not None else None

    via: Literal["launch", "origin"] | None = None
    run_task: ScheduledTask | None = None
    run_error: Exception | None = None
    if run_task_id := root.labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY):
        via = "launch"
    elif run_task_id := root.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY):
        via = "origin"
    if run_task_id:
        try:
            run_task = read(run_task_id)
        except Exception as exc:
            _logger.exception("could not load the automation session %s launches from", source.id)
            run_error = exc
        heads_run_tree = via == "launch" or (
            SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY in root.labels
            or (
                run_task is not None
                and run_task.continues_session
                and run_task.session_id == root.id
            )
        )
        if not heads_run_tree:
            run_task_id, run_task, via = None, None, None
    policy_task_id = root.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY) or None
    if policy_task_id == SCHEDULED_TASK_POLICIES_CLEARED:
        policy_task_id = None
    policy_task: ScheduledTask | None = None
    if policy_task_id and read_policy_task:
        if policy_task_id != run_task_id:
            policy_task = read(policy_task_id)
        elif run_error is not None:
            raise run_error
        else:
            policy_task = run_task
    if not run_task_id and not policy_task_id:
        return None
    return LaunchTree(
        root=root,
        run_task_id=run_task_id or None,
        run_task=run_task,
        via=via,
        policy_task_id=policy_task_id,
        policy_task=policy_task,
    )


def launch_policies(tree: LaunchTree, policy_store: Any | None) -> tuple[ScheduledTaskPolicy, ...]:
    """The policies a session launched from *tree* must be given.

    Those of the automation that keeps policies on the tree's root: its own while
    its row exists, deleted or not, and once the row is gone the ones it left on
    the root, so a session that outlives its automation still hands them on. A
    root no automation keeps policies on costs no read. Blocking; a store that
    fails raises.
    """
    if tree.policy_task_id is None:
        return ()
    if tree.policy_task is not None:
        return tree.policy_task.policies
    if policy_store is None:
        raise TaskPoliciesNotSet
    return _kept_task_policies(policy_store, tree.policy_task_id, tree.root.id)


async def set_launched_session_policies(
    tree: LaunchTree | Exception | None,
    session_id: str,
    *,
    enabled: bool,
    conversation_store: Any,
    policy_store: Any | None,
) -> None:
    """Give a session launched from a session an automation keeps policies on those policies.

    A launched session is its own root, so it inherits nothing from its
    launcher; its own children inherit from it. It is labelled with the
    automation first, so a session it launches in turn is given the policies too.

    :param tree: What :func:`resolve_launch_tree` found for the launching
        session, or the error it raised.
    :param enabled: Whether the automation policies feature is on. Off, a launch
        from a session an automation keeps policies on is refused without
        reading or writing any policy. A lookup that failed refuses the launch
        either way: the launcher's root could not be read, so it may be guarded.
    :raises OmnigentError: The policies could not be found out or set, or the
        feature is off, so the launch must not go on.
    """
    if tree is None:
        return
    try:
        if isinstance(tree, Exception):
            raise tree
        if tree.policy_task_id is None:
            return
        if not enabled:
            raise AutomationPoliciesDisabled
        policies = await asyncio.to_thread(launch_policies, tree, policy_store)
        if policies:
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {SCHEDULED_TASK_POLICIES_LABEL_KEY: tree.policy_task_id},
            )
            await sync_task_policies(policy_store, tree.policy_task_id, policies, session_id)
    except AutomationPoliciesDisabled as exc:
        raise OmnigentError(
            "This session has an automation's policies, and automation policies are "
            "turned off on this server, so it cannot start another session until they "
            "are back on",
            code=ErrorCode.CONFLICT,
        ) from exc
    except Exception as exc:
        raise OmnigentError(
            "Could not give the new session the policies of the automation it was "
            "launched from, so it was not started",
            # Not a 5xx: the create is undone, and callers read a 5xx as unconfirmed.
            code=ErrorCode.CONFLICT,
        ) from exc
