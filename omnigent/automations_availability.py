"""Hide tool groups from callers whose server gate turns them off."""

from __future__ import annotations

from dataclasses import replace

from omnigent.spec.types import AgentSpec

# Sent on the runner's bundle download because the gate is per caller while the
# runner caches one parsed spec per bundle.
AUTOMATIONS_HEADER = "X-Omnigent-Automations"
# Same, for the owner-Inbox tools; runners keep them only when it is "1".
USER_INBOX_HEADER = "X-Omnigent-User-Inbox"
# Same, for the space tools; runners keep them only when it is "1".
SPACES_HEADER = "X-Omnigent-Spaces"
# Same, for the A2UI surface tools; runners keep them only when it is "1".
A2UI_HEADER = "X-Omnigent-A2ui"
# Sent by the runner on its bundle download: the tool groups added after older runners
# that it accepts in a spec's ``tool_groups``. The server takes the others out of the
# bundle, because an older runner's parser refuses a group it doesn't know.
ACCEPTED_TOOL_GROUPS_HEADER = "X-Omnigent-Accepted-Tool-Groups"
# Tool groups a runner may not know; ones it doesn't list in that header are taken out.
NEGOTIATED_TOOL_GROUPS: frozenset[str] = frozenset({"spaces", "a2ui"})


def without_scheduled_task_tools(spec: AgentSpec) -> AgentSpec:
    """Return *spec* and its sub-agents with the scheduled-task tool group off."""
    return replace(
        spec,
        tool_groups=replace(spec.tool_groups, scheduled_tasks=False),
        sub_agents=[without_scheduled_task_tools(child) for child in spec.sub_agents],
    )


def without_user_inbox_tools(spec: AgentSpec) -> AgentSpec:
    """Return *spec* and its sub-agents with the user Inbox tool group off."""
    return replace(
        spec,
        tool_groups=replace(spec.tool_groups, user_inbox=False),
        sub_agents=[without_user_inbox_tools(child) for child in spec.sub_agents],
    )


def without_space_tools(spec: AgentSpec) -> AgentSpec:
    """Return *spec* and its sub-agents with the space tool group off."""
    return replace(
        spec,
        tool_groups=replace(spec.tool_groups, spaces=False),
        sub_agents=[without_space_tools(child) for child in spec.sub_agents],
    )


def without_a2ui_tools(spec: AgentSpec) -> AgentSpec:
    """Return *spec* and its sub-agents with the A2UI surface tool group off."""
    return replace(
        spec,
        tool_groups=replace(spec.tool_groups, a2ui=False),
        sub_agents=[without_a2ui_tools(child) for child in spec.sub_agents],
    )
