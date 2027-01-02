"""Hide the memory tools from runners whose server cannot serve them."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnigent.spec.types import AgentSpec

MEMORY_READ_TOOL_NAMES = frozenset({"memory_search", "memory_get", "memory_list"})

# Sent on the runner's bundle download. Unlike the automations gate, a missing
# header means "no memory": servers that predate it have no /v1/memory routes.
MEMORY_HEADER = "X-Omnigent-Memory"
# Backend search capability, independent of the user's preference.
MEMORY_SEARCH_HEADER = "X-Omnigent-Memory-Search"
# An explicit user choice, not a missing backend or rollout grant.
MEMORY_OPT_OUT_HEADER = "X-Omnigent-Memory-Opted-Out"
MEMORY_PREFERENCE_HEADER = "X-Omnigent-Memory-Preference"
MEMORY_IF_MATCH_HEADER = "X-Omnigent-Memory-If-Match"
MEMORY_CONTENT_CHANGED_FIELD = "memory_content_changed"


def memory_content_hash(content: str) -> str:
    """Hash the exact UTF-8 content observed by a memory tool."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def with_memory_preference(spec: AgentSpec) -> AgentSpec:
    """Record that the server supports a live preference lookup."""
    return replace(
        spec,
        memory_preference_available=True,
        sub_agents=[with_memory_preference(child) for child in spec.sub_agents],
    )


def without_memory_tools(spec: AgentSpec, *, opted_out: bool = False) -> AgentSpec:
    """Return *spec* and its sub-agents with the memory tool group off."""
    return replace(
        spec,
        memory_opted_out=opted_out,
        memory_authored=(
            spec.memory_authored
            if spec.memory_authored is not None or not opted_out
            else spec.tool_groups.memory
        ),
        tool_groups=replace(spec.tool_groups, memory=False),
        sub_agents=[without_memory_tools(child, opted_out=opted_out) for child in spec.sub_agents],
    )


def with_authored_memory_tools(spec: AgentSpec) -> AgentSpec:
    """Restore only groups suppressed by a preference, preserving the authored choice."""
    return replace(
        spec,
        memory_opted_out=False,
        tool_groups=replace(
            spec.tool_groups,
            memory=spec.memory_authored
            if spec.memory_authored is not None
            else spec.tool_groups.memory,
        ),
        sub_agents=[with_authored_memory_tools(child) for child in spec.sub_agents],
    )


def without_memory_search(spec: AgentSpec) -> AgentSpec:
    """Return *spec* and its sub-agents without ``memory_search``."""
    return replace(
        spec,
        memory_search_available=False,
        sub_agents=[without_memory_search(child) for child in spec.sub_agents],
    )
