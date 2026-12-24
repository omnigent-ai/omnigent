"""Session harness metadata shared by the project and session planes."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy.exc import StatementError

from omnigent.entities import Agent, Conversation
from omnigent.errors import OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.stores import AgentStore


def resolve_continuation_harness(
    conversation: Conversation,
    *,
    agent: Agent | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    preserve_acp_namespace: bool = False,
) -> str | None:
    """The continuation's harness, optionally retaining its named ACP identity."""
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

    wrapped = native_coding_agent_for_wrapper_label(conversation.labels.get(WRAPPER_LABEL_KEY))
    return (
        wrapped.harness
        if wrapped is not None
        else resolve_session_harness(
            conversation,
            agent=agent,
            agent_store=agent_store,
            agent_cache=agent_cache,
            preserve_acp_namespace=preserve_acp_namespace,
        )
    )


def resolve_session_harness(
    conv: Conversation | None,
    *,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    agents_by_id: Mapping[str, Agent] | None = None,
    agent: Agent | None = None,
    preserve_acp_namespace: bool = False,
) -> str | None:
    """
    Resolve the canonical harness for a conversation's bound agent.

    A stored override wins; otherwise load the bound agent's spec and resolve
    its executor, including a named sub-agent. Missing or unreadable specs
    resolve to ``None``.

    :param conv: The conversation entity, or ``None``.
    :param agent_store: Optional store for resolving the bound agent.
    :param agent_cache: Optional cache for loading the bound agent spec.
    :param agents_by_id: Optional preloaded agents, avoiding per-session store reads.
    :param agent: The bound agent row when the caller already holds it, so
        the store is not read again. Ignored unless it is ``conv``'s agent.
    :param preserve_acp_namespace: Keep the named ACP agent when comparing
        model compatibility instead of folding it into the ACP family.
    :returns: The canonical harness (e.g. ``"openai-agents"`` or
        ``"claude-sdk"``), or ``None`` when unavailable.
    """
    if conv is None:
        return None
    # A persisted per-session override (validated + canonicalized at
    # create) wins over the spec's declared harness, so the snapshot
    # reports what the runner actually spawns.
    if conv.harness_override:
        return conv.harness_override
    if conv.agent_id is None:
        return None
    try:
        from omnigent.harness_aliases import canonicalize_harness
        from omnigent.runtime import get_agent_cache

        if agents_by_id is not None:
            agent = agents_by_id.get(conv.agent_id)
        elif agent is None or agent.id != conv.agent_id:
            if agent_store is None:
                from omnigent.runtime._globals import _agent_store

                agent_store = _agent_store
            if agent_store is None:
                return None
            agent = agent_store.get(conv.agent_id)
        if agent is None:
            return None
        if agent_cache is None:
            agent_cache = get_agent_cache()
        spec = agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        executor = spec.executor
        # For a bundled-agent head sub-agent, report the HEAD's own harness,
        # not the bundle brain's — `harness` is this session's provider family
        # (a gpt head runs codex, not the claude-sdk brain). Falls back to the
        # brain harness when the head declares none or can't be matched.
        if conv.sub_agent_name:
            from omnigent.runtime.workflow import _find_spec_by_name

            sub = _find_spec_by_name(spec, conv.sub_agent_name)
            if sub is not None:
                executor = sub.executor
        harness = (
            executor.config.get("harness") or spec.executor.config.get("harness") or executor.type
        )
        if preserve_acp_namespace:
            from omnigent.inference_config import normalize_inference_harness

            return normalize_inference_harness(harness)
        return canonicalize_harness(harness) or harness
    # UUID bind failures are wrapped by SQLAlchemy; do not hide broader DB errors.
    except (
        KeyError,
        AttributeError,
        ValueError,
        ImportError,
        OSError,
        RuntimeError,
        StatementError,
        # A corrupt/unparseable cached bundle (e.g. a spec-load race) must
        # degrade the same as a missing agent, not crash the caller.
        OmnigentError,
    ):
        return None
