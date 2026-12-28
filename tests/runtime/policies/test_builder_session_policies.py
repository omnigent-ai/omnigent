"""Tests for session and default policy loading in :func:`build_policy_engine`.

Verifies that enabled session policies stored via the CRUD API are
loaded by the builder, converted to :class:`FunctionPolicySpec`,
resolved to :class:`FunctionPolicy` instances, and participate in
engine evaluation alongside spec-declared policies.

Also covers DB-stored default policies (``session_id IS NULL``) and the
:func:`_load_default_policy_specs` TTL-cache behaviour.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import cachetools
import pytest

from omnigent.entities import Policy as StoredPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.function import FunctionPolicy
from omnigent.policies.registry import load_registry
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.builder import (
    _DEFAULT_POLICY_SPECS_CACHE,
    _DEFAULT_POLICY_SPECS_KEY,
    _SESSION_POLICY_SPECS_CACHE,
    _load_default_policy_specs,
    _load_session_policy_specs,
    _stored_policy_to_spec,
    build_policy_engine,
    invalidate_default_policy_specs_cache,
    invalidate_session_policy_specs_cache,
    policy_specs_cache_age,
)
from omnigent.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    Phase,
    PolicyAction,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

# Handlers attached by these fixtures. They are declared in this module's
# POLICY_REGISTRY and loaded through the real registry, so attachment and
# runtime validation both accept them.
POLICY_REGISTRY = [
    {"handler": handler}
    for handler in (
        "myorg.policies.allow_all",
        "myorg.policies.deny_all",
        "myorg.policies.rate_limit",
        "myorg.policies.simple_check",
        "tests.resources.examples._shared.tool_functions.block_division",
        "tests.resources.examples._shared.tool_functions.block_long_sleep",
    )
]


@pytest.fixture(autouse=True)
def _register_fixture_policy_handlers() -> Iterator[None]:
    load_registry(extra_modules=[__name__])
    yield
    load_registry()


# ── _stored_policy_to_spec ──────────────────────────────────────────────────


def test_stored_python_policy_to_spec() -> None:
    """A stored ``type="python"`` policy converts to a FunctionPolicySpec.

    The FunctionRef must carry the handler as ``path`` and
    ``factory_params`` as ``arguments``. ``on`` must be ``None``
    so the engine skips phase filtering (callable self-selects).
    """
    stored = StoredPolicy(
        id="836115190a01c5c536c2bdbbeff76c6c",
        name="rate_limit",
        session_id="0099dc8be6d82871e2e450424d46d1b7",
        scope="session",
        created_at=1000,
        type="python",
        handler="myorg.policies.rate_limit",
        factory_params={"limit": 10},
    )
    spec = _stored_policy_to_spec(stored)

    assert spec is not None
    assert isinstance(spec, FunctionPolicySpec)
    assert spec.name == "rate_limit"
    assert spec.on is None
    assert spec.function is not None
    assert spec.function.path == "myorg.policies.rate_limit"
    assert spec.function.arguments == {"limit": 10}


def test_stored_python_policy_with_unregistered_handler_is_rejected() -> None:
    """A stored python policy naming an unregistered handler is never converted."""
    stored = StoredPolicy(
        id="5e1c0f3b9a7d4c2e8b6f1a0d9c3e7b25",
        name="unregistered",
        session_id="0099dc8be6d82871e2e450424d46d1b7",
        scope="session",
        created_at=1000,
        type="python",
        handler="example_org.policies.unregistered_gate",
        factory_params=None,
    )

    with pytest.raises(OmnigentError, match="not a registered policy handler") as excinfo:
        _stored_policy_to_spec(stored)
    assert excinfo.value.code == ErrorCode.INVALID_INPUT


def test_stored_python_policy_without_factory_params() -> None:
    """A stored Python policy with no factory_params gets ``arguments=None``."""
    stored = StoredPolicy(
        id="da881c94710f663083e832772c9846a5",
        name="simple",
        session_id="0099dc8be6d82871e2e450424d46d1b7",
        scope="session",
        created_at=1000,
        type="python",
        handler="myorg.policies.simple_check",
    )
    spec = _stored_policy_to_spec(stored)

    assert spec is not None
    assert isinstance(spec, FunctionPolicySpec)
    assert spec.function is not None
    assert spec.function.arguments is None


def test_stored_url_policy_raises() -> None:
    """A stored ``type="url"`` policy is rejected loudly, not skipped.

    URL policy evaluation is unimplemented; converting one must raise
    rather than silently return ``None`` (which would let an operator
    store a guardrail that never enforces).
    """
    stored = StoredPolicy(
        id="0649a4ce3cc08828d91e43d38b2d5f4c",
        name="external",
        session_id="0099dc8be6d82871e2e450424d46d1b7",
        scope="session",
        created_at=1000,
        type="url",
        handler="https://example.com/eval",
    )
    with pytest.raises(OmnigentError) as excinfo:
        _stored_policy_to_spec(stored)
    assert excinfo.value.code == ErrorCode.INVALID_INPUT
    assert "url" in str(excinfo.value)
    assert "external" in str(excinfo.value)


# ── _load_session_policy_specs ──────────────────────────────────────────────


def test_load_session_policy_specs_none_store() -> None:
    """When ``policy_store`` is ``None``, returns an empty list."""
    assert _load_session_policy_specs("0099dc8be6d82871e2e450424d46d1b7", None) == []


def test_load_session_policy_specs_caches_result(db_uri: str) -> None:
    """A second call returns the cached result without hitting the store.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    store = SqlAlchemyPolicyStore(db_uri)
    store.create(
        policy_id="761d8d3f506e256fe5a0a871cf9599fc",
        session_id=conv.id,
        name="cache_test",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    _SESSION_POLICY_SPECS_CACHE.clear()

    first = _load_session_policy_specs(conv.id, store)
    store.create(
        policy_id="05a4f08244fca2e47f8fcf558fac5d4c",
        session_id=conv.id,
        name="cache_test2",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    second = _load_session_policy_specs(conv.id, store)

    assert second is first


def test_invalidate_session_policy_specs_cache(db_uri: str) -> None:
    """Invalidating the cache forces the next call to re-read from the store.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    store = SqlAlchemyPolicyStore(db_uri)
    store.create(
        policy_id="7b281600bfa993299f67187e524a49fb",
        session_id=conv.id,
        name="inv_policy1",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    _SESSION_POLICY_SPECS_CACHE.clear()

    first = _load_session_policy_specs(conv.id, store)
    assert len(first) == 1

    store.create(
        policy_id="31ec3b5f905b29ebddd6f7a1a5570547",
        session_id=conv.id,
        name="inv_policy2",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    invalidate_session_policy_specs_cache(conv.id)

    second = _load_session_policy_specs(conv.id, store)
    assert len(second) == 2


class _CorruptedTTLCache(cachetools.TTLCache[Any, Any]):
    """TTLCache whose expiry links are broken, as after unlocked writes."""

    def __init__(self) -> None:
        super().__init__(maxsize=64, ttl=30)

    def expire(self, time: Any = None) -> Any:
        raise KeyError((0, "conv_corrupted"))


def test_corrupted_session_cache_falls_back_to_db_and_resets(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A raising session-policy cache never fails the engine build.

    The DB specs are still enforced, a warning is logged, and the
    corrupted backing is replaced so later builds cache normally again.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="3f0c2b8e6a9d4e1f8b7a6c5d4e3f2a1b",
        session_id=conv.id,
        name="survives_corruption",
        type="python",
        handler="tests.resources.examples._shared.tool_functions.block_long_sleep",
    )
    corrupted = _CorruptedTTLCache()
    monkeypatch.setattr(_SESSION_POLICY_SPECS_CACHE, "_backing", corrupted)

    with caplog.at_level(logging.WARNING, logger="omnigent.db.workspace_cache"):
        engine = build_policy_engine(
            spec=_make_minimal_spec(),
            conversation_id=conv.id,
            conversation_store=conv_store,
            policy_store=policy_store,
        )

    assert engine.policies[0].spec.name == "survives_corruption"
    assert "Resetting workspace-scoped cache" in caplog.text
    assert _SESSION_POLICY_SPECS_CACHE._backing is not corrupted
    first = _load_session_policy_specs(conv.id, policy_store)
    assert _load_session_policy_specs(conv.id, policy_store) is first


def test_load_session_policy_specs_filters_disabled(db_uri: str) -> None:
    """Disabled policies are excluded from the loaded specs.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    store = SqlAlchemyPolicyStore(db_uri)
    store.create(
        policy_id="fd0deac497210bc17cba2e1c66afe833",
        session_id=conv.id,
        name="enabled_policy",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    store.create(
        policy_id="96eef7369235e1bacfd949e6447f0eeb",
        session_id=conv.id,
        name="disabled_policy",
        type="python",
        handler="myorg.policies.deny_all",
        enabled=False,
    )

    specs = _load_session_policy_specs(conv.id, store)

    assert len(specs) == 1
    assert specs[0].name == "enabled_policy"


def test_load_session_policy_specs_rejects_enabled_url(db_uri: str) -> None:
    """An enabled url-type session policy raises at load time (fail closed).

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    store = SqlAlchemyPolicyStore(db_uri)
    store.create(
        policy_id="0649a4ce3cc08828d91e43d38b2d5f4c",
        session_id=conv.id,
        name="external",
        type="url",
        handler="https://example.com/eval",
        enabled=True,
    )

    with pytest.raises(OmnigentError) as excinfo:
        _load_session_policy_specs(conv.id, store)
    assert excinfo.value.code == ErrorCode.INVALID_INPUT


# ── build_policy_engine integration ─────────────────────────────────────────


def _make_minimal_spec() -> AgentSpec:
    """Build a minimal AgentSpec with no guardrails.

    :returns: An :class:`AgentSpec` with all required fields set to
        minimal values and no guardrails.
    """
    return AgentSpec(
        spec_version=1,
        name="test-agent",
    )


def test_build_engine_includes_session_policies(db_uri: str) -> None:
    """Session policies from the store appear in the engine's policy list.

    Creates a session policy pointing at a test callable, builds the
    engine, and verifies the callable was resolved into a FunctionPolicy.

    :param db_uri: Per-test SQLite URI.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="b52655498c35d115250d7f89a3422b5f",
        session_id=conv.id,
        name="test_policy",
        type="python",
        # Point at a real callable in the test resources.
        handler="tests.resources.examples._shared.tool_functions.block_long_sleep",
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    assert isinstance(engine.policies[0], FunctionPolicy)
    assert engine.policies[0].spec.name == "test_policy"
    assert [p.spec.name for p in engine.policies[-2:]] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_build_engine_no_store_returns_noop(db_uri: str) -> None:
    """Without a policy store, the engine has no policies (noop).

    :param db_uri: Per-test SQLite URI.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id="ad563e906854634c49e1a6fd2fbb31d4",
        conversation_store=conv_store,
        policy_store=None,
    )

    # No user-declared policies, but the mandatory approval guards are always present.
    assert [p.spec.name for p in engine.policies] == [
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_build_engine_ordering_session_agent_admin(db_uri: str) -> None:
    """Policy evaluation order is session → agent → admin.

    Creates one policy at each layer and verifies their position
    in the engine's policy list matches the documented contract.

    :param db_uri: Per-test SQLite URI.
    """
    handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"

    # Agent-declared policy via spec guardrails.
    agent_policy = FunctionPolicySpec(
        name="agent_policy",
        on=None,
        function=FunctionRef(path=handler),
    )
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        guardrails=GuardrailsSpec(policies=[agent_policy]),
    )

    # Admin (server-wide default) policy.
    admin_policy = FunctionPolicySpec(
        name="admin_policy",
        on=None,
        function=FunctionRef(path=handler),
    )

    # Session policy from the store.
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="28cb2620dd5d5ba3cb7560b76843cc03",
        session_id=conv.id,
        name="session_policy",
        type="python",
        handler=handler,
    )

    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conv_store,
        default_policies=[admin_policy],
        policy_store=policy_store,
    )

    names = [p.spec.name for p in engine.policies]
    assert names == [
        "session_policy",
        "agent_policy",
        "admin_policy",
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


# ── Sub-agent session policy inheritance ───────────────────────────────────


def test_subagent_inherits_root_session_policies(db_uri: str) -> None:
    """Session policies on the root conversation propagate to sub-agents.

    Creates a root conversation with a session policy, spawns a
    sub-agent (child conversation), and verifies that the child's
    policy engine includes the root's session policy.

    :param db_uri: Per-test SQLite URI.
    """
    handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"

    conv_store = SqlAlchemyConversationStore(db_uri)
    root_conv = conv_store.create_conversation()
    child_conv = conv_store.create_conversation(
        parent_conversation_id=root_conv.id,
        kind="sub_agent",
    )

    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="c6de31de238a26c347a7c3d8d5a74c3a",
        session_id=root_conv.id,
        name="root_guard",
        type="python",
        handler=handler,
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=child_conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    names = [p.spec.name for p in engine.policies]
    assert "root_guard" in names, f"root session policy not inherited by sub-agent; got {names}"
    assert names.count("__ask_on_scheduled_task_change") == 1
    # Root policy should come before the ask_on_add_policy sentinel.
    assert names.index("root_guard") < names.index("__ask_on_add_policy")


async def test_stale_row_moved_under_a_root_budget_is_gated_on_the_new_tree(
    db_uri: str,
) -> None:
    """A caller's row naming a policy-free root cannot skip the spend its new root caps.

    The sub-agent was recreated beneath a root whose session policy is a cost
    budget. Only the fresh read sees that root, and it must load the new tree.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    old_root = conv_store.create_conversation()
    child = conv_store.create_conversation(parent_conversation_id=old_root.id, kind="sub_agent")
    stale_row = conv_store.get_conversation(child.id)

    await conv_store.delete_conversation(child.id)
    new_root = conv_store.create_conversation()
    conv_store.set_session_usage(new_root.id, {"total_cost_usd": 3.0})
    conv_store.create_conversation(
        conversation_id=child.id, parent_conversation_id=new_root.id, kind="sub_agent"
    )
    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="4e7a1c9b2d6f40e8a3b5c7d9e1f2a4b6",
        session_id=new_root.id,
        name="root_budget",
        type="python",
        handler="omnigent.policies.builtins.cost.cost_budget",
        factory_params={"max_cost_usd": 1.0},
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=child.id,
        conversation_store=conv_store,
        policy_store=policy_store,
        conversation=stale_row,
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL, content={"name": "Bash", "arguments": {}}, tool_name="Bash"
        ),
        read_only=True,
    )

    assert result.action == PolicyAction.DENY, result.reason
    assert result.deciding_policies == ["root_budget"]


def test_subagent_exact_duplicate_keeps_root_policy_order(db_uri: str) -> None:
    """An identical child policy cannot move its root copy later.

    Root and child carry structurally identical policies (same name,
    handler, params), so only the root copy should remain. Keeping its
    original position prevents the child from moving the guardrail behind
    a later root policy.

    :param db_uri: Per-test SQLite URI.
    """
    handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"

    conv_store = SqlAlchemyConversationStore(db_uri)
    root_conv = conv_store.create_conversation()
    child_conv = conv_store.create_conversation(
        parent_conversation_id=root_conv.id,
        kind="sub_agent",
    )

    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="c6de31de238a26c347a7c3d8d5a74c3a",
        session_id=root_conv.id,
        name="shared_guard",
        type="python",
        handler=handler,
    )
    policy_store.create(
        policy_id="f4a8c2e6b0d1c3e5f7a9b2d4e6c8a0b1",
        session_id=root_conv.id,
        name="root_policy_after_guard",
        type="python",
        handler="tests.resources.examples._shared.tool_functions.block_division",
    )
    policy_store.create(
        policy_id="86507aab3e1f97f6b1bace6058204f1a",
        session_id=child_conv.id,
        name="shared_guard",
        type="python",
        handler=handler,
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=child_conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    names = [p.spec.name for p in engine.policies]
    assert names.count("shared_guard") == 1, (
        f"expected exactly 1 'shared_guard', got {names.count('shared_guard')} in {names}"
    )
    assert names.index("shared_guard") < names.index("root_policy_after_guard"), (
        f"expected the root guard to retain its original position; got {names}"
    )


def test_subagent_same_name_different_handler_keeps_root_policy(db_uri: str) -> None:
    """A child policy squatting an inherited policy's name must not drop it.

    Root has a guardrail; the child has a *different* policy reusing its
    name. Both instances must be in the child's engine (the root's first),
    so a name collision cannot neutralize the inherited guardrail.

    :param db_uri: Per-test SQLite URI.
    """
    root_handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"
    child_handler = "tests.resources.examples._shared.tool_functions.block_division"

    conv_store = SqlAlchemyConversationStore(db_uri)
    root_conv = conv_store.create_conversation()
    child_conv = conv_store.create_conversation(
        parent_conversation_id=root_conv.id,
        kind="sub_agent",
    )

    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="5b2c1f7a9d3e4c8ab6f0d1e2c3a4b5d6",
        session_id=root_conv.id,
        name="shared_guard",
        type="python",
        handler=root_handler,
    )
    policy_store.create(
        policy_id="9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b",
        session_id=child_conv.id,
        name="shared_guard",
        type="python",
        handler=child_handler,
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=child_conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    shared = [
        p
        for p in engine.policies
        if isinstance(p, FunctionPolicy) and p.spec.name == "shared_guard"
    ]
    handlers = [p.spec.function.path for p in shared if p.spec.function is not None]
    assert handlers == [root_handler, child_handler], (
        f"expected the inherited root policy to survive the name collision "
        f"(root first, child appended); got handlers {handlers}"
    )


def test_subagent_same_name_different_params_keeps_root_policy(db_uri: str) -> None:
    """A looser same-handler child policy must not replace the root's.

    Root and child share name and handler but differ in factory params
    (the child's limit is effectively no-op). Both must run so the
    stricter root configuration still enforces.

    :param db_uri: Per-test SQLite URI.
    """
    handler = "omnigent.policies.builtins.safety.max_tool_calls_per_session"

    conv_store = SqlAlchemyConversationStore(db_uri)
    root_conv = conv_store.create_conversation()
    child_conv = conv_store.create_conversation(
        parent_conversation_id=root_conv.id,
        kind="sub_agent",
    )

    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
        session_id=root_conv.id,
        name="tool_budget",
        type="python",
        handler=handler,
        factory_params={"limit": 1},
    )
    policy_store.create(
        policy_id="6d5c4b3a2f1e0d9c8b7a6f5e4d3c2b1a",
        session_id=child_conv.id,
        name="tool_budget",
        type="python",
        handler=handler,
        factory_params={"limit": 100000},
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=child_conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    budgets = [
        p
        for p in engine.policies
        if isinstance(p, FunctionPolicy) and p.spec.name == "tool_budget"
    ]
    args = [p.spec.function.arguments for p in budgets if p.spec.function is not None]
    assert args == [{"limit": 1}, {"limit": 100000}], (
        f"expected both same-named configurations to run (strict root first); got {args}"
    )


def test_root_session_does_not_double_load(db_uri: str) -> None:
    """A root conversation (no parent) loads its own policies once.

    Ensures the root-inheritance path is a no-op when the
    conversation is already the root (``root_conversation_id == id``).

    :param db_uri: Per-test SQLite URI.
    """
    handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"

    conv_store = SqlAlchemyConversationStore(db_uri)
    root_conv = conv_store.create_conversation()

    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="c6de31de238a26c347a7c3d8d5a74c3a",
        session_id=root_conv.id,
        name="root_only",
        type="python",
        handler=handler,
    )

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=root_conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    names = [p.spec.name for p in engine.policies]
    assert names.count("root_only") == 1, (
        f"root policy loaded {names.count('root_only')} times in {names}"
    )


# ── _load_default_policy_specs ──────────────────────────────────────────────


def test_load_default_policy_specs_none_store() -> None:
    """When ``policy_store`` is ``None``, returns an empty list."""
    assert _load_default_policy_specs(None) == []


def test_load_default_policy_specs_skips_url_type(db_uri: str) -> None:
    """A default policy with ``type='url'`` is skipped, not raised.

    Unlike session policies (where an unsupported type raises loudly),
    unsupported-type default policies must not crash engine construction
    globally — they are logged and skipped so a stale row can't cause a
    server-wide outage.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    store = SqlAlchemyPolicyStore(db_uri)
    # Insert a url-type default directly via the store (bypassing the route
    # guard that rejects url defaults at creation time).
    store.create_default(
        policy_id="fe00550b91828f5ab080225d7982fa8a",
        name="url_default",
        type="url",
        handler="https://example.com/eval",
        enabled=True,
    )
    store.create_default(
        policy_id="9630be719cf8872a30e0d820fc737c30",
        name="python_default",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    # Should not raise — url policy is skipped, python policy is included.
    specs = _load_default_policy_specs(store)

    assert len(specs) == 1
    assert specs[0].name == "python_default"


def test_load_default_policy_specs_skips_unregistered_handler(db_uri: str) -> None:
    """A default row whose handler is no longer registered is skipped, not raised.

    Engine construction runs for every session, so one stale default row must not
    break it.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    store = SqlAlchemyPolicyStore(db_uri)
    store.create_default(
        policy_id="3c9f1e7a0b2d4f86a1c5e9d7b3f0a2e4",
        name="stale_default",
        type="python",
        handler="example_org.policies.removed_gate",
        enabled=True,
    )
    store.create_default(
        policy_id="7d2a6b4e9c1f48a0b5d3e8f2a6c9b1d7",
        name="python_default",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    specs = _load_default_policy_specs(store)

    assert [spec.name for spec in specs] == ["python_default"]


def test_load_default_policy_specs_filters_disabled(db_uri: str) -> None:
    """Disabled default policies are excluded from the loaded specs.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    store = SqlAlchemyPolicyStore(db_uri)
    store.create_default(
        policy_id="8b0c52d27883a504e03b87ac6d10abae",
        name="enabled_default",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    store.create_default(
        policy_id="b5edc7521a4113f7a2931c06458f8416",
        name="disabled_default",
        type="python",
        handler="myorg.policies.deny_all",
        enabled=False,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    specs = _load_default_policy_specs(store)

    assert len(specs) == 1
    assert specs[0].name == "enabled_default"


def test_load_default_policy_specs_caches_result(db_uri: str) -> None:
    """A second call returns the cached result without hitting the store.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    store = SqlAlchemyPolicyStore(db_uri)
    store.create_default(
        policy_id="5be4b4fa96edbc18615a67e62dc34dae",
        name="cache_test",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    first = _load_default_policy_specs(store)
    # Add a second default policy directly — bypasses the cache.
    store.create_default(
        policy_id="3577c758d2840a6ed1149b2a04611222",
        name="cache_test2",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    second = _load_default_policy_specs(store)

    # Cache hit: second call returns the same object as first, missing the new policy.
    assert second is first


def test_invalidate_default_policy_specs_cache(db_uri: str) -> None:
    """Invalidating the cache forces the next call to re-read from the store.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    store = SqlAlchemyPolicyStore(db_uri)
    store.create_default(
        policy_id="b991d86d83432c7b91fc08127e31a153",
        name="inv_policy1",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    first = _load_default_policy_specs(store)
    assert len(first) == 1

    store.create_default(
        policy_id="2574142d58ba1496e7339bc1043fa206",
        name="inv_policy2",
        type="python",
        handler="myorg.policies.allow_all",
        enabled=True,
    )
    invalidate_default_policy_specs_cache()

    second = _load_default_policy_specs(store)
    assert len(second) == 2


# ── build_policy_engine: DB default policies integration ────────────────────


def test_build_engine_includes_db_default_policies(db_uri: str) -> None:
    """DB-stored default policies appear in the engine's policy list.

    :param db_uri: Per-test SQLite URI.
    """
    handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create_default(
        policy_id="ed307f905af1d035ee90159d05a92d70",
        name="db_default_policy",
        type="python",
        handler=handler,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    engine = build_policy_engine(
        spec=_make_minimal_spec(),
        conversation_id=conv.id,
        conversation_store=conv_store,
        policy_store=policy_store,
    )

    names = [p.spec.name for p in engine.policies]
    assert "db_default_policy" in names


def test_build_engine_ordering_session_agent_db_default_admin(db_uri: str) -> None:
    """Policy evaluation order is session → agent → DB default → YAML admin.

    :param db_uri: Per-test SQLite URI.
    """
    handler = "tests.resources.examples._shared.tool_functions.block_long_sleep"

    agent_policy = FunctionPolicySpec(
        name="agent_policy",
        on=None,
        function=FunctionRef(path=handler),
    )
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        guardrails=GuardrailsSpec(policies=[agent_policy]),
    )
    yaml_admin_policy = FunctionPolicySpec(
        name="yaml_admin_policy",
        on=None,
        function=FunctionRef(path=handler),
    )

    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation()
    policy_store = SqlAlchemyPolicyStore(db_uri)
    policy_store.create(
        policy_id="28cb2620dd5d5ba3cb7560b76843cc03",
        session_id=conv.id,
        name="session_policy",
        type="python",
        handler=handler,
    )
    policy_store.create_default(
        policy_id="efbd7a351c1b7024b7671f1c5096cac3",
        name="db_default_policy",
        type="python",
        handler=handler,
    )
    _DEFAULT_POLICY_SPECS_CACHE.clear()

    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conv_store,
        default_policies=[yaml_admin_policy],
        policy_store=policy_store,
    )

    names = [p.spec.name for p in engine.policies]
    assert names == [
        "session_policy",
        "agent_policy",
        "db_default_policy",
        "yaml_admin_policy",
        "__ask_on_add_policy",
        "__ask_on_scheduled_task_change",
    ]


def test_policy_specs_cache_age_tracks_the_older_store_read(db_uri: str) -> None:
    """A no-policy answer is as old as the older of the two lists behind it.

    A list no longer cached counts as a full TTL old, and without a store
    there is nothing to go stale.

    :param db_uri: Per-test SQLite URI from the root conftest.
    """
    store = SqlAlchemyPolicyStore(db_uri)
    session_id = "0f4a9f8e7d6c5b4a39281706f5e4d3c2"
    _DEFAULT_POLICY_SPECS_CACHE.clear()
    _SESSION_POLICY_SPECS_CACHE.clear()
    assert policy_specs_cache_age(session_id, None) == 0.0
    assert policy_specs_cache_age(session_id, store) == 30.0

    _load_default_policy_specs(store)
    _load_session_policy_specs(session_id, store)
    assert policy_specs_cache_age(session_id, store) < 1.0

    specs, loaded_at = _SESSION_POLICY_SPECS_CACHE[session_id]
    _SESSION_POLICY_SPECS_CACHE[session_id] = (specs, loaded_at - 20.0)
    assert 20.0 <= policy_specs_cache_age(session_id, store) < 21.0
    assert _DEFAULT_POLICY_SPECS_KEY in _DEFAULT_POLICY_SPECS_CACHE
    _DEFAULT_POLICY_SPECS_CACHE.clear()
    _SESSION_POLICY_SPECS_CACHE.clear()
