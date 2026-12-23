"""Host-aware fallback selection shared by Factory roles and Slack watchers."""

from collections.abc import Callable, Collection, Mapping

from omnigent.entities import Agent
from omnigent.errors import OmnigentError
from omnigent.harness_availability import harness_launch_availability
from omnigent.native.native_coding_agents import (
    NATIVE_CODING_AGENTS,
    native_coding_agent_for_agent_name,
)
from omnigent.runtime.agent_cache import AgentCache


def host_compatible(
    agent: Agent,
    *,
    configured_harnesses: Mapping[str, object] | None,
    agent_cache: AgentCache | None,
    require_ready: bool = False,
) -> bool:
    """Check the effective harness, loading a cold custom selection for strict readiness."""
    from omnigent.server.launch_resolver import resolve_launch_harness

    if not configured_harnesses:
        return not require_ready
    spec = agent_cache.peek_spec(agent.id, agent.bundle_location) if agent_cache else None
    if (
        spec is None
        and require_ready
        and (not agent.operator_authored or native_coding_agent_for_agent_name(agent.name) is None)
    ):
        if agent_cache is None:
            return False
        try:
            spec = agent_cache.load_spec(
                agent.id, agent.bundle_location, expand_env=agent.operator_authored
            )
        except (OmnigentError, KeyError, ValueError, ImportError, OSError):
            return False
    harness = resolve_launch_harness(agent, None, spec)
    available, _ = harness_launch_availability(harness, configured_harnesses)
    return available is True if require_ready else available is not False


def resolve_fallback_agent(
    *,
    default_agent_name: str | None,
    lookup: Callable[[str], Agent | None],
    usable: Callable[[Agent], bool],
    configured_harnesses: Mapping[str, object] | None,
    agent_cache: AgentCache | None,
    require_ready: bool = False,
    suppressed_agent_names: Collection[str] = (),
    restrict_to_agent_names: Collection[str] | None = None,
) -> tuple[Agent | None, list[str]]:
    """Try the deployment preference, then registered native agents in registry order."""

    def listed(name: str) -> bool:
        return name not in suppressed_agent_names and (
            not restrict_to_agent_names or name in restrict_to_agent_names
        )

    blocked = []
    if default_agent_name and listed(default_agent_name):
        agent = lookup(default_agent_name)
        if agent is not None and usable(agent):
            if host_compatible(
                agent,
                configured_harnesses=configured_harnesses,
                agent_cache=agent_cache,
                require_ready=True,
            ):
                return agent, []

    # Skip indexed lookups for incompatible natives unless failure needs a diagnostic.
    advisory_candidate = None
    for native in NATIVE_CODING_AGENTS:
        if not listed(native.agent_name):
            continue
        ready, _ = harness_launch_availability(native.harness, configured_harnesses)
        if ready is False or (require_ready and ready is not True):
            blocked.append(native)
            continue
        agent = lookup(native.agent_name)
        if agent is not None and agent.operator_authored and usable(agent):
            if host_compatible(
                agent,
                configured_harnesses=configured_harnesses,
                agent_cache=agent_cache,
                require_ready=require_ready or bool(configured_harnesses),
            ):
                return agent, []
            if (
                not require_ready
                and advisory_candidate is None
                and host_compatible(
                    agent, configured_harnesses=configured_harnesses, agent_cache=agent_cache
                )
            ):
                # Interactive roles can attempt an advisory harness if no ready option exists.
                advisory_candidate = agent
            blocked.append(native)
    if advisory_candidate is not None:
        return advisory_candidate, []
    return None, [
        native.display_name
        for native in blocked
        if (agent := lookup(native.agent_name)) is not None
        and agent.operator_authored
        and usable(agent)
    ]
