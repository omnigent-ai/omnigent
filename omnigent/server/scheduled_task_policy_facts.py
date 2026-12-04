"""What the scheduled-task approval policy learns about an agent's update: the stored task.

The policy decides from the tool arguments alone, so an update that restates every
setting looks the same whether it changes them or not. This provider looks up the task
the update would change and hands its current settings to the policy, which then asks
only for changes that widen what the task can do.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from omnigent.policies.builtins.safety import SCHEDULED_TASK_FACTS_KEY
from omnigent.server.proactive_agent import is_proactive_task
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    without_legacy_sandbox_workspace,
)
from omnigent.server.scheduled.harness_settings import resolved_default_permission_mode
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnigent.entities.scheduled_task import ScheduledTask
    from omnigent.stores import AgentStore, ConversationStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_UPDATE_TOOL = "sys_scheduled_task_update"
_logger = logging.getLogger(__name__)


def _snapshot(task: ScheduledTask) -> dict[str, Any]:
    """The task's settings as an update would compare them."""
    task = without_legacy_sandbox_workspace(task)
    return {
        "id": task.id,
        "name": task.name,
        "prompt": task.prompt,
        "rrule": task.rrule,
        "timezone": task.timezone,
        "state": task.state,
        "agent_id": task.agent_id,
        "permission_mode": task.permission_mode,
        "model_override": task.model_override,
        "reasoning_effort": task.reasoning_effort,
        "mcp_services": list(task.mcp_services),
        "max_cost_usd": task.max_cost_usd,
        "session_mode": task.session_mode,
        "session_id": task.session_id,
        "workspace": task.workspace,
        "base_branch": task.base_branch,
        "execution_target": task.execution_target,
        "host_id": task.host_id,
        "project_id": task.project_id,
        "catch_up_window_seconds": task.catch_up_window_seconds,
    }


def _session_project(conversations: ConversationStore, conversation_id: str) -> str | None:
    """The project the calling session, or the session it was spawned under, is filed in."""
    conversation = conversations.get_conversation(conversation_id)
    if conversation is None:
        return None
    if conversation.project_id:
        return conversation.project_id
    root_id = conversation.root_conversation_id
    if root_id and root_id != conversation.id:
        root = conversations.get_conversation(root_id)
        return root.project_id if root is not None else None
    return None


def _agent_default_mode(
    agents: AgentStore | None, agent_cache: Any, agent_id: str
) -> tuple[str | None, bool]:
    """The mode the task's agent starts a fresh run in, and whether the host's CLI picks it."""
    if agents is None:
        return None, False
    try:
        agent = agents.get(agent_id)
    except Exception:
        _logger.warning("Could not load scheduled task agent %s", agent_id, exc_info=True)
        return None, False
    return resolved_default_permission_mode(agent, agent_cache)


def scheduled_task_tool_facts(
    tasks: ScheduledTaskStore,
    conversations: ConversationStore,
    conversation_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    agents: AgentStore | None = None,
    agent_cache: Any = None,
) -> dict[str, Any] | None:
    """The stored task an agent's update would change, when it's one of its own project's.

    A task with no permission mode of its own runs in its agent's default, so that
    default is looked up too, as ``agent_default_permission_mode`` (``None`` when unknown)
    and ``agent_default_set_by_host`` (the host's CLI settings pick it).

    :param tasks: Scheduled task store.
    :param conversations: Conversation store, for the calling session's project and owner.
    :param conversation_id: The calling session.
    :param tool_name: The tool being called; only updates get facts.
    :param arguments: The call's arguments, e.g. ``{"scheduled_task_id": "...", ...}``.
    :param agents: Agent store, for the task's agent.
    :param agent_cache: Agent bundle cache, to read that agent's default mode.
    :returns: ``{"scheduled_task": {...}}`` when the session's owner owns the task and the
        task is filed in the session's project, else ``None``, which keeps the approval.
    """
    if tool_name != _UPDATE_TOOL:
        return None
    task_id = arguments.get("scheduled_task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        return None
    project_id = _session_project(conversations, conversation_id)
    if not project_id:
        return None
    task = tasks.get(task_id.strip())
    if task is None or is_proactive_task(task) or not task.project_id:
        return None
    if not owns_scheduled_task(task, conversations.get_session_owner(conversation_id)):
        return None
    task_project, session_project = normalize_uuid(task.project_id), normalize_uuid(project_id)
    if task_project is None or task_project != session_project:
        return None
    snapshot = _snapshot(task)
    if task.permission_mode is None:
        mode, set_by_host = _agent_default_mode(agents, agent_cache, task.agent_id)
        snapshot["agent_default_permission_mode"] = mode
        snapshot["agent_default_set_by_host"] = set_by_host
    return {SCHEDULED_TASK_FACTS_KEY: snapshot}


def scheduled_task_tool_facts_provider(
    tasks: ScheduledTaskStore,
    conversations: ConversationStore,
    *,
    agents: AgentStore | None = None,
    agent_cache: Any = None,
) -> Callable[[str, str, dict[str, Any]], dict[str, Any] | None]:
    """Bind :func:`scheduled_task_tool_facts` to one server's stores."""

    def provide(
        conversation_id: str, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any] | None:
        return scheduled_task_tool_facts(
            tasks,
            conversations,
            conversation_id,
            tool_name,
            arguments,
            agents=agents,
            agent_cache=agent_cache,
        )

    return provide
