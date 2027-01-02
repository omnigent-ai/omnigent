"""The agents a Factory project's identities may run.

An identity may run the owner's personal agents, its project's agents and the
server's agents; any other ``agent_id`` is ignored, so the identity inherits the
project's agent. Identity sessions run with the owner's credentials, so an agent, or a
sub-agent, whose spec opts into skipping approval, read the way session create reads a
spec's own launch settings, is refused when an identity is set to use it and when an
identity's session starts.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
from omnigent.entities import Agent, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.role_launch import role_acp_permission_modes
from omnigent.factory.ticket_store import parse_id
from omnigent.harness_aliases import canonicalize_harness
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.workflow import _find_spec_by_name
from omnigent.server.auth import canonical_owner
from omnigent.spec import AgentSpec
from omnigent.stores import AgentStore
from omnigent.stores.agent_store import is_original_agent

# SDK modes must preserve their harness's permission or server-policy approval path.
_DEFAULT_SDK_ROLE_MODES: frozenset[str | None] = frozenset({None, "default"})
_ACP_ROLE_MODES: frozenset[str | None] = frozenset({None, "auto", "default", "ask"})
_SDK_ROLE_PERMISSION_MODES: dict[str, frozenset[str | None]] = {
    "claude-sdk": frozenset({"default", "acceptEdits", "plan"}),
    "cursor": frozenset({"ask"}),
    "acp": _ACP_ROLE_MODES,
    # An ACP harness with its own modes also keeps approval in those that don't skip it.
    **{
        name: _ACP_ROLE_MODES | frozenset(role_acp_permission_modes(name))
        for name in ACP_CLI_HARNESSES
    },
    **dict.fromkeys(
        ("copilot", "goose", "qwen", "pi", "hermes", "openai-agents"),
        _DEFAULT_SDK_ROLE_MODES,
    ),
}


class AgentSource(Protocol):
    """Where the rules read agents and their specs: the Factory runtime."""

    @property
    def agent_store(self) -> AgentStore | None: ...

    @property
    def agent_cache(self) -> AgentCache | None: ...


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def find_agent(factory: AgentSource, agent_id: str) -> Agent | None:
    """The agent *agent_id* names, or ``None`` when it isn't an agent id or has none."""
    if factory.agent_store is None or parse_id(agent_id) is None:
        return None
    return factory.agent_store.get_for_factory(agent_id)


def agent_owner(project: Project) -> str | None:
    """Who owns *project*'s agents: its owner, or the local user on a single-user server.

    The same :func:`omnigent.server.auth.canonical_owner` project deletion
    detaches by, so creation and deletion always name the same person.
    """
    return canonical_owner(project.user_id)


def is_owner_agent(agent: Agent, project: Project) -> bool:
    """Whether *agent* is one the owner of *project* keeps: a user agent they own whose
    bundle is stored under its own id, as their agent lists show.

    A fork or switch copy that stores another agent's bundle doesn't count. A
    conversation that uses an agent doesn't make it a copy, so it plays no part.
    """
    return (
        agent.kind == "user"
        and is_original_agent(agent.id, agent.bundle_location)
        and agent.created_by == agent_owner(project)
    )


#: Why an agent someone other than the owner chose was refused.
PROJECT_OR_SERVER_AGENT = (
    "Choose one of this project's agents or a server agent; only the owner chooses "
    "one of their personal agents"
)


def usable_by_identities(agent: Agent, project: Project, *, personal: bool = True) -> bool:
    """Whether *project*'s identities may run *agent*: a server agent, or one of the
    owner's own agents that belongs to *project* or, when *personal*, is personal.

    A team project's Manager choosing an agent passes ``personal=False``, so there the
    owner's personal agents stay the owner's to choose.
    """
    if agent.operator_authored:
        return True
    allowed = (None, project.id) if personal else (project.id,)
    return is_owner_agent(agent, project) and agent.project_id in allowed


def spec_skips_approval(spec: AgentSpec, *, harness_override: str | None = None) -> bool:
    """Whether *spec* opts into skipping approval: the launch args session create
    derives from it for an interactive session, or an SDK ``permission_mode``."""
    # Imported here: the session routes import the Factory runtime, which imports this.
    from omnigent.server.launch_resolver import (
        _derive_terminal_launch_args_from_spec,
        _spec_harness,
    )
    from omnigent.server.scheduled.fire import launch_args_skip_approval

    harness = canonicalize_harness(harness_override) or _spec_harness(spec)
    mode = spec.executor.config.get("permission_mode")
    if mode is not None and not isinstance(mode, str):
        return True
    if not harness.endswith("-native"):
        mode = mode or None
        if mode not in _SDK_ROLE_PERMISSION_MODES.get(harness, frozenset()):
            return True
    try:
        launch_args = _derive_terminal_launch_args_from_spec(spec, headless_defaults=False)
    except ValueError:
        return True
    return launch_args_skip_approval(launch_args or [], harness=harness) or (
        spec.executor.config.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES
    )


def require_agent_keeps_approval(
    factory: AgentSource, agent: Agent, whose: str, *, sub_agent_name: str | None = None
) -> None:
    """Refuse *agent*, or its sub-agent *sub_agent_name*, when either's spec opts into
    skipping approval or can't be read.

    :param whose: Who would run it, for the error, e.g. ``"Reviewer"``.
    :param sub_agent_name: The sub-agent of *agent* the session runs, if any.
    :raises OmnigentError: ``INVALID_INPUT`` in any of those cases.
    """
    require_cached_agent_keeps_approval(
        factory.agent_cache, agent, whose, sub_agent_name=sub_agent_name
    )


def require_cached_agent_keeps_approval(
    cache: AgentCache | None,
    agent: Agent,
    whose: str,
    *,
    sub_agent_name: str | None = None,
    harness_override: str | None = None,
) -> AgentSpec:
    """Return the validated effective spec without requiring an enabled Factory runtime."""
    if cache is None:
        raise _invalid("This server can't check the agents identities run")
    try:
        spec = cache.load_spec(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
    except Exception as exc:
        raise _invalid(f"Couldn't read the agent {agent.name!r} to check how it runs") from exc
    return require_spec_keeps_approval(
        spec, whose, sub_agent_name=sub_agent_name, harness_override=harness_override
    )


def require_spec_keeps_approval(
    spec: AgentSpec,
    whose: str,
    *,
    sub_agent_name: str | None = None,
    harness_override: str | None = None,
) -> AgentSpec:
    """Validate and return the effective role spec, including its selected sub-agent."""
    from omnigent.factory.role_launch import require_role_launch_flags

    require_role_launch_flags(spec.executor.config.get("terminal_launch_args"))
    if spec_skips_approval(spec) or (
        sub_agent_name is None
        and harness_override is not None
        and spec_skips_approval(spec, harness_override=harness_override)
    ):
        raise _invalid(
            f"The agent {spec.name!r} opts into skipping approval, so {whose} can't run it"
        )
    if sub_agent_name is None:
        return spec
    sub_spec = _find_spec_by_name(spec, sub_agent_name)
    sub_agent = f"sub-agent {sub_agent_name!r}"
    if sub_spec is None:
        raise _invalid(f"Couldn't find the {sub_agent} of {spec.name!r} to check how it runs")
    require_role_launch_flags(sub_spec.executor.config.get("terminal_launch_args"))
    if spec_skips_approval(sub_spec) or (
        harness_override is not None
        and spec_skips_approval(sub_spec, harness_override=harness_override)
    ):
        raise _invalid(f"The {sub_agent} opts into skipping approval, so {whose} can't run it")
    return sub_spec


def role_spec_launch_args(
    spec: AgentSpec, labels: Mapping[str, Any], launch_args: object, whose: str
) -> list[str] | None:
    """Validate an uploaded role spec and metadata before any placement side effects."""
    from omnigent.factory.role_launch import (
        require_role_labels,
        require_role_launch_flags,
        role_permission_args,
    )
    from omnigent.server.launch_resolver import _spec_harness

    require_spec_keeps_approval(spec, whose)
    require_role_labels(labels)
    require_role_launch_flags(launch_args)
    return role_permission_args(_spec_harness(spec), spec.executor.config.get("permission_mode"))


def resolved_agent(factory: AgentSource, project: Project, agent_id: str | None) -> Agent | None:
    """Resolve the role's agent column, falling back to the project for unavailable agents."""
    if agent_id is None:
        return None
    agent = find_agent(factory, agent_id)
    return agent if agent is not None and usable_by_identities(agent, project) else None
