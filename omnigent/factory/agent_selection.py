"""Host-aware fallback selection shared by Factory roles and Slack watchers."""

from collections.abc import Callable, Collection, Mapping

from omnigent.entities import Agent
from omnigent.errors import OmnigentError
from omnigent.harness_availability import harness_launch_availability
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.runtime.agent_cache import AgentCache


def _harness_readiness(
    agent: Agent,
    configured_harnesses: Mapping[str, object] | None,
    agent_cache: AgentCache | None,
) -> bool | None:
    from omnigent.server.launch_resolver import resolve_launch_harness

    if not configured_harnesses:
        return None
    if agent_cache is None:
        return False
    try:
        spec = agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (OmnigentError, KeyError, ValueError, ImportError, OSError):
        return False
    harness = resolve_launch_harness(agent, None, spec)
    ready, _ = harness_launch_availability(harness, configured_harnesses)
    return ready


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
            if _harness_readiness(agent, configured_harnesses, agent_cache) is True:
                return agent, []

    advisory_candidate = None
    for native in NATIVE_CODING_AGENTS:
        if not listed(native.agent_name):
            continue
        agent = lookup(native.agent_name)
        if agent is None or not agent.operator_authored or not usable(agent):
            continue
        ready = _harness_readiness(agent, configured_harnesses, agent_cache)
        if ready is True:
            return agent, []
        if ready is None and not require_ready:
            if not configured_harnesses:
                return agent, []
            if advisory_candidate is None:
                advisory_candidate = agent
        blocked.append(native.display_name)
    return (advisory_candidate, []) if advisory_candidate else (None, blocked)
