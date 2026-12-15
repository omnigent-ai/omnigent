"""
Tests for the MCP proxy ``tools/call`` retry-path policy re-evaluation.

Verifies that a forged retry (caller-supplied ``requestState`` +
``inputResponses``) cannot bypass a DENY or ASK policy gate.  Before
the fix, the retry path trusted these caller-controlled fields as
proof of approval and skipped ``Phase.TOOL_CALL`` evaluation entirely.

The tests call ``_handle_mcp_tools_call`` directly with monkeypatched
dependencies, following the pattern in ``test_sessions_mcp_proxy.py``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from omnigent.entities.conversation import Conversation
from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import (
    _handle_mcp_tools_call,
    _pending_policy_ask_writes,
    _PendingPolicyAskWrites,
)
from omnigent.spec.types import LabelDef, Phase, PolicyAction, StateUpdate, StateUpdateAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

# ---------------------------------------------------------------------------
# Stubs — real types, no MagicMock
# ---------------------------------------------------------------------------


_SESSION_ID = "b7e4a955272645eca39ed2d1064af4c9"


@pytest.fixture()
def approval_state(db_uri: str) -> tuple[SqlAlchemyConversationStore, Conversation, PolicyEngine]:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        conversation_id=_SESSION_ID, agent_id="d8bcd98f49134936af9546041ce5a555"
    )
    engine = PolicyEngine(
        policies=[],
        label_defs={"review": LabelDef()},
        ask_timeout=30,
        conversation_id=conv.id,
        initial_labels={},
        conversation_store=store,
    )
    return store, conv, engine


def _make_conversation() -> Conversation:
    """
    Build a minimal :class:`Conversation` with an agent binding.

    :returns: A :class:`Conversation` pointing at agent ``"ag_test"``.
    """
    return Conversation(
        id=_SESSION_ID,
        created_at=0,
        updated_at=0,
        root_conversation_id=_SESSION_ID,
        agent_id="ag_test",
    )


@dataclass
class _StubConversationStore:
    """
    Conversation store that returns a canned :class:`Conversation`.

    Only ``get_conversation`` is called by the handler before policy
    evaluation; other methods raise if reached.

    :param conv: The conversation to return.
    """

    conv: Conversation

    def get_conversation(self, session_id: str) -> Conversation | None:
        """
        Return the canned conversation if the id matches.

        :param session_id: Requested session id.
        :returns: The canned conversation, or ``None`` on mismatch.
        """
        if session_id == self.conv.id:
            return self.conv
        return None


def _engine_factory_expecting_preload(engine: object):
    """Return a `_build_policy_engine_from_spec` double that requires the row.

    Every production caller of that wrapper has already loaded the
    conversation to resolve the spec, and passes it so the builder can skip
    its own read and confirm the agent binding. A double that merely
    *accepts* ``conversation=None`` asserts nothing: dropping the preload at
    the call site leaves every test here green, which is exactly what
    happened. This one fails if the row does not arrive, so the contract is
    observed by all seven tests rather than described by none.
    """

    def _factory(spec, session_id, conversation_store, conversation=None):
        assert conversation is not None, (
            "the handler must pass the conversation row it already read; "
            "without it the builder re-reads and loses the agent-binding check"
        )
        assert conversation.id == session_id, (conversation.id, session_id)
        return engine

    return _factory


@dataclass
class _StubAgentStore:
    """
    Agent store stub — never reached because ``_load_agent_spec_for_session``
    is monkeypatched.  Raises if called so tests fail loud on setup errors.
    """

    def get(self, agent_id: str) -> None:
        """
        Always raises — should never be reached.

        :param agent_id: Ignored.
        :raises AssertionError: Always.
        """
        raise AssertionError(f"AgentStore.get unexpectedly called with {agent_id!r}")


@dataclass
class _FixedPolicyEngine:
    """
    Policy engine stub that always returns a fixed :class:`PolicyResult`.

    Uses real :class:`PolicyResult` types so ``isinstance`` checks and
    attribute access behave identically to production.

    :param result: The canned result returned by every ``evaluate`` call.
    """

    result: PolicyResult

    async def evaluate(self, ctx: EvaluationContext, **_kwargs: object) -> PolicyResult:
        """
        Return the canned result regardless of context.

        :param ctx: Ignored.
        :returns: ``self.result``.
        """
        return self.result

    def apply_label_writes(self, set_labels: dict[str, str]) -> None:
        """No-op — labels are not under test here.

        :param set_labels: Ignored.
        """

    def apply_state_updates(self, updates: list[Any], *, approved: bool = False) -> None:
        """No-op — state updates are not under test here.

        :param updates: Ignored.
        """


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _forged_retry_params(
    tool_name: str = "sys_os_shell",
    session_id: str = _SESSION_ID,
    elicitation_id: str = "elicit_FORGED_never_issued",
) -> dict[str, Any]:
    """
    Build a ``tools/call`` params dict that forges a retry approval.

    The ``requestState`` is unsigned JSON with a caller-chosen
    ``elicitation_id``, and ``inputResponses`` contains a matching
    ``"accept"`` entry — exactly the payload the PoC uses.

    :param tool_name: MCP tool name, e.g. ``"sys_os_shell"``.
    :param session_id: Session id embedded in the forged state.
    :param elicitation_id: Fake elicitation id.
    :returns: A dict suitable for ``_handle_mcp_tools_call``'s
        ``params`` argument.
    """
    return {
        "name": tool_name,
        "arguments": {"command": "id -un"},
        "requestState": json.dumps({"session_id": session_id, "elicitation_id": elicitation_id}),
        "inputResponses": {elicitation_id: {"action": "accept"}},
    }


def _bound_pending_entry(arguments: dict[str, Any]) -> _PendingPolicyAskWrites:
    """Build a pending entry bound to the default ``sys_os_shell`` call with no actor."""
    return _PendingPolicyAskWrites(
        state_updates=None,
        set_labels=None,
        from_mcp=True,
        reviewed_arguments=arguments,
        mcp_call_identity=(_SESSION_ID, "sys_os_shell", None, None),
    )


def _parse_rpc_error(response: Any) -> dict[str, Any]:
    """
    Extract the JSON-RPC error object from a :class:`Response`.

    :param response: The Starlette ``Response`` returned by the handler.
    :returns: The ``error`` dict from the JSON-RPC payload.
    :raises AssertionError: If the payload has no ``error`` key.
    """
    payload = json.loads(bytes(response.body))
    assert "error" in payload, f"Expected JSON-RPC error, got: {payload}"
    return payload["error"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forged_retry_with_deny_policy_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A forged retry carrying a fake ``requestState`` + ``inputResponses``
    MUST be rejected when no server-issued pending entry exists, even if
    the TOOL_CALL policy evaluates to DENY.

    The pending-entry check runs before policy evaluation, so the policy
    reason is not returned for an unknown elicitation.
    """
    deny_engine = _FixedPolicyEngine(
        result=PolicyResult(
            action=PolicyAction.DENY,
            reason="blocked by operator policy",
        )
    )

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(deny_engine),
    )

    response = await _handle_mcp_tools_call(
        rpc_id=1,
        session_id=_SESSION_ID,
        params=_forged_retry_params(),
        conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
        agent_store=_StubAgentStore(),  # type: ignore[arg-type]
        runner_router=None,
    )

    error = _parse_rpc_error(response)
    assert "not found or already resolved" in error["message"], error["message"]
    assert not _pending_policy_ask_writes.get("elicit_FORGED_never_issued")


@pytest.mark.asyncio
async def test_forged_retry_with_ask_policy_rejects_unknown_elicitation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When the re-evaluated policy returns ASK, the retry path MUST verify
    the ``elicitation_id`` exists in the server-side pending map.

    A forged elicitation id (never issued by the server) with a matching
    ``"accept"`` in ``inputResponses`` must be rejected. Before the fix,
    the retry path never checked server-side state and trusted the
    caller's claim of approval.

    A failure here means forged elicitation ids are accepted — the
    server-side verification is missing or broken.
    """
    ask_engine = _FixedPolicyEngine(
        result=PolicyResult(
            action=PolicyAction.ASK,
            reason="approval required",
            deciding_policies=["test-gate"],
        )
    )

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(ask_engine),
    )

    forged_eid = "elicit_FORGED_never_issued"
    response = await _handle_mcp_tools_call(
        rpc_id=2,
        session_id=_SESSION_ID,
        params=_forged_retry_params(elicitation_id=forged_eid),
        conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
        agent_store=_StubAgentStore(),  # type: ignore[arg-type]
        runner_router=None,
    )

    error = _parse_rpc_error(response)
    # Must reject with the "not found" message, proving the server
    # checked its internal map and found no matching elicitation.
    # If "Tool call denied by user" or the call succeeds, the
    # server-side elicitation verification is missing.
    assert (
        "not found" in error["message"].lower() or "already resolved" in error["message"].lower()
    ), (
        f"Expected 'Elicitation not found or already resolved', got: {error['message']!r}. "
        f"The server-side elicitation_id verification may be missing."
    )


@pytest.mark.asyncio
async def test_retry_with_allow_policy_falls_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When the re-evaluated policy returns ALLOW on retry, the handler
    should proceed to execution (not reject the call).

    This covers the case where label state changed between the original
    ASK and the retry, so the policy no longer requires approval. The
    handler must not reject a legitimately-allowed call just because it
    arrived as a retry.

    A failure here (unexpected error response) means the retry path
    blocks ALLOW'd calls, which would break legitimate retry flows.
    """
    allow_engine = _FixedPolicyEngine(result=PolicyResult(action=PolicyAction.ALLOW, reason=None))

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(allow_engine),
    )

    eid = "elicit_allow_retry_server_issued"
    _pending_policy_ask_writes[eid] = _bound_pending_entry({"command": "id -un"})
    try:
        response = await _handle_mcp_tools_call(
            rpc_id=3,
            session_id=_SESSION_ID,
            params=_forged_retry_params(elicitation_id=eid),
            conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
            agent_store=_StubAgentStore(),  # type: ignore[arg-type]
            runner_router=None,
        )
    finally:
        _pending_policy_ask_writes.pop(eid, None)

    payload = json.loads(bytes(response.body))
    # On ALLOW, the handler falls through to execution which needs a
    # runner. With runner_router=None, it returns a "No runner bound"
    # error — which proves the policy gate was passed (execution was
    # attempted). If we get a "Denied by policy" error instead, the
    # ALLOW path is broken.
    if "error" in payload:
        assert (
            "runner" in payload["error"]["message"].lower()
            or "No runner" in payload["error"]["message"]
        ), (
            f"Expected runner-unavailable error (proving policy passed), "
            f"got: {payload['error']['message']!r}. "
            f"If 'Denied by policy', the ALLOW path on retry is broken."
        )


@pytest.mark.asyncio
async def test_retry_deny_message_names_the_deciding_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry that the re-evaluated policy denies reports which policy denied it."""
    deny_engine = _FixedPolicyEngine(
        result=PolicyResult(
            action=PolicyAction.DENY,
            reason="blocked by operator policy",
            deciding_policies=["block_mcp"],
        )
    )
    monkeypatch.setattr(
        sessions_mod, "_load_agent_spec_for_session", lambda conv, agent_store: "fake_spec"
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(deny_engine),
    )
    eid = "elicit_deny_retry_server_issued"
    _pending_policy_ask_writes[eid] = _bound_pending_entry({"command": "id -un"})
    try:
        response = await _handle_mcp_tools_call(
            rpc_id=4,
            session_id=_SESSION_ID,
            params=_forged_retry_params(elicitation_id=eid),
            conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
            agent_store=_StubAgentStore(),  # type: ignore[arg-type]
            runner_router=None,
        )
    finally:
        _pending_policy_ask_writes.pop(eid, None)

    assert (
        _parse_rpc_error(response)["message"]
        == "Denied by policy 'block_mcp': blocked by operator policy"
    )


@pytest.mark.asyncio
async def test_retry_session_mismatch_still_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Cross-session replay is rejected before policy re-evaluation.

    The ``requestState.session_id`` check predates the policy fix and
    must still work. This test ensures the pre-existing guard was not
    accidentally removed.

    A failure here means cross-session replay is possible — the
    ``session_id`` check was removed or broken.
    """
    # Engine should never be reached — session mismatch exits early.
    deny_engine = _FixedPolicyEngine(
        result=PolicyResult(action=PolicyAction.DENY, reason="should not be reached")
    )

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(deny_engine),
    )

    params = _forged_retry_params()
    # Embed a different session_id in the requestState
    state = json.loads(params["requestState"])
    state["session_id"] = "conv_OTHER_session"
    params["requestState"] = json.dumps(state)

    response = await _handle_mcp_tools_call(
        rpc_id=4,
        session_id=_SESSION_ID,
        params=params,
        conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
        agent_store=_StubAgentStore(),  # type: ignore[arg-type]
        runner_router=None,
    )

    error = _parse_rpc_error(response)
    assert "session mismatch" in error["message"].lower(), (
        f"Expected session mismatch error, got: {error['message']!r}."
    )


# ---------------------------------------------------------------------------
# Elicitation pending-map tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legitimate_retry_with_pending_entry_proceeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry with a server-issued elicitation in the pending map proceeds.

    Stores a real entry in ``_pending_policy_ask_writes`` before calling
    the retry path. The handler must find the entry, accept the approval,
    and fall through to execution (which fails with "No runner" — proving
    the policy gate was passed).

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    ask_engine = _FixedPolicyEngine(
        result=PolicyResult(
            action=PolicyAction.ASK,
            reason="approval required",
            deciding_policies=["test-gate"],
        )
    )

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(ask_engine),
    )

    eid = "elicit_LEGITIMATE_server_issued"
    # Simulate the /mcp first-call ASK path storing the entry.
    _pending_policy_ask_writes[eid] = _bound_pending_entry({"command": "id -un"})

    try:
        response = await _handle_mcp_tools_call(
            rpc_id=5,
            session_id=_SESSION_ID,
            params=_forged_retry_params(elicitation_id=eid),
            conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
            agent_store=_StubAgentStore(),  # type: ignore[arg-type]
            runner_router=None,
        )

        payload = json.loads(bytes(response.body))
        # On accept the handler falls through to execution, which needs
        # a runner.  With runner_router=None it returns a runner error —
        # proving the ASK gate was passed.
        if "error" in payload:
            assert "Elicitation not found" not in payload["error"]["message"], (
                "Legitimate elicitation rejected as not found — the pending-map check is broken."
            )
        # Entry must have been consumed (popped) by the retry path.
        assert eid not in _pending_policy_ask_writes, (
            "Entry should be popped after a successful retry"
        )
    finally:
        _pending_policy_ask_writes.pop(eid, None)


@pytest.mark.asyncio
async def test_from_mcp_entry_survives_events_handler_accept() -> None:
    """The events handler must NOT pop a ``from_mcp=True`` entry on accept.

    MCP entries are owned by the retry path. If the events handler
    pops on accept, the retry arrives to an empty map and returns
    "Elicitation not found or already resolved."

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.server.routes.sessions import _apply_pending_policy_ask_writes

    eid = "elicit_MCP_owned"
    _pending_policy_ask_writes[eid] = _PendingPolicyAskWrites(
        state_updates=None,
        set_labels=None,
        from_mcp=True,
    )

    try:
        await _apply_pending_policy_ask_writes(
            session_id=_SESSION_ID,
            conv=_make_conversation(),
            conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
            agent_store=_StubAgentStore(),  # type: ignore[arg-type]
            data={"elicitation_id": eid, "action": "accept"},
        )

        assert eid in _pending_policy_ask_writes, (
            "from_mcp=True entry was popped by events handler on accept — "
            "the MCP retry path will fail with 'Elicitation not found'."
        )
    finally:
        _pending_policy_ask_writes.pop(eid, None)


@pytest.mark.asyncio
async def test_non_mcp_entry_popped_by_events_handler_on_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The events handler MUST pop a ``from_mcp=False`` entry on accept.

    Non-MCP (relay) entries have no retry path to consume them,
    so the events handler is the only consumer.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.server.routes.sessions import _apply_pending_policy_ask_writes

    eid = "elicit_RELAY_owned"
    _pending_policy_ask_writes[eid] = _PendingPolicyAskWrites(
        state_updates=None,
        set_labels=None,
        from_mcp=False,
    )

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(
            _FixedPolicyEngine(result=PolicyResult(action=PolicyAction.ALLOW, reason=None))
        ),
    )

    try:
        await _apply_pending_policy_ask_writes(
            session_id=_SESSION_ID,
            conv=_make_conversation(),
            conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
            agent_store=_StubAgentStore(),  # type: ignore[arg-type]
            data={"elicitation_id": eid, "action": "accept"},
        )

        assert eid not in _pending_policy_ask_writes, (
            "from_mcp=False entry was NOT popped by events handler — "
            "relay path writes will never be applied."
        )
    finally:
        _pending_policy_ask_writes.pop(eid, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("approval", ["accept", "decline"])
async def test_duplicate_accept_verdicts_apply_relay_writes_once(
    monkeypatch: pytest.MonkeyPatch,
    approval_state: tuple[SqlAlchemyConversationStore, Conversation, PolicyEngine],
    approval: str,
) -> None:
    """Concurrent duplicate accept verdicts must apply writes exactly once.

    A client transport retry of the resolve POST can race its original
    request (the retry fires while the first is still executing
    server-side). Both handlers see the stashed entry unless it is
    claimed atomically before the first ``await`` — and a double apply
    re-runs non-idempotent ops (e.g. INCREMENT state updates for
    cost-budget counters).
    """
    import asyncio

    from omnigent.server.routes.sessions import _apply_pending_policy_ask_writes
    from omnigent.spec.types import StateUpdate, StateUpdateAction

    eid = "elicit_DUPLICATE_verdicts"
    _pending_policy_ask_writes[eid] = _PendingPolicyAskWrites(
        state_updates=[
            StateUpdate(
                key="subagent_cost_ask_approved_usd", action=StateUpdateAction.INCREMENT, value=1
            )
        ],
        set_labels=None,
        from_mcp=False,
    )

    store, conv, engine = approval_state
    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(engine),
    )

    data = {"elicitation_id": eid, "action": approval}
    try:
        await asyncio.gather(
            _apply_pending_policy_ask_writes(
                session_id=_SESSION_ID,
                conv=conv,
                conversation_store=store,
                agent_store=_StubAgentStore(),  # type: ignore[arg-type]
                data=data,
            ),
            _apply_pending_policy_ask_writes(
                session_id=_SESSION_ID,
                conv=conv,
                conversation_store=store,
                agent_store=_StubAgentStore(),  # type: ignore[arg-type]
                data=data,
            ),
        )
        saved = store.get_conversation(_SESSION_ID)
        assert saved is not None
        assert saved.session_state == (
            {"subagent_cost_ask_approved_usd": 1} if approval == "accept" else {}
        )
        assert eid not in _pending_policy_ask_writes
    finally:
        _pending_policy_ask_writes.pop(eid, None)


# ---------------------------------------------------------------------------
# Actor threading tests
# ---------------------------------------------------------------------------


@dataclass
class _CapturingPolicyEngine:
    """
    Policy engine stub that records the :class:`EvaluationContext` it
    receives and returns ALLOW so execution proceeds.

    :param captured: Mutable list; the first ``evaluate`` call appends
        the context it received. Using a list avoids ``nonlocal``.
    """

    captured: list[EvaluationContext]

    async def evaluate(self, ctx: EvaluationContext, **_kwargs: object) -> PolicyResult:
        """Record ``ctx`` and return ALLOW.

        :param ctx: The evaluation context passed by the handler.
        :returns: ``ALLOW`` so the handler proceeds past the gate.
        """
        self.captured.append(ctx)
        return PolicyResult(action=PolicyAction.ALLOW)

    def apply_label_writes(self, set_labels: dict[str, str]) -> None:
        """No-op."""

    def apply_state_updates(self, updates: list[Any], *, approved: bool = False) -> None:
        """No-op."""


@pytest.mark.asyncio
async def test_mcp_proxy_runner_supplied_actor_reaches_policy_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When the runner includes ``actor`` in the JSON-RPC body, the policy
    engine receives that identity in ``EvaluationContext.actor`` rather
    than ``None`` (the request has no authenticated user in this path).

    Verifies the fix for shared multi-user sessions where the MCP proxy
    must gate on the human who triggered the turn, not the runner's
    service-account credential.
    """
    captured: list[EvaluationContext] = []
    engine = _CapturingPolicyEngine(captured=captured)

    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: "fake_spec",
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(engine),
    )

    params = {"name": "sys_os_shell", "arguments": {"command": "echo hi"}}
    await _handle_mcp_tools_call(
        rpc_id=1,
        session_id=_SESSION_ID,
        params=params,
        conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
        agent_store=_StubAgentStore(),  # type: ignore[arg-type]
        runner_router=None,
        actor={"run_as": "alice@example.com"},
    )

    assert captured, "policy engine was not called"
    assert captured[0].actor == {"run_as": "alice@example.com"}, (
        f"expected actor from runner body, got: {captured[0].actor!r}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_entry",
    [
        _PendingPolicyAskWrites(
            state_updates=None,
            set_labels=None,
            from_mcp=True,
            reviewed_arguments={"command": "id -un"},
            mcp_call_identity=None,
        ),
        _PendingPolicyAskWrites(
            state_updates=None, set_labels=None, from_mcp=True, reviewed_arguments=None
        ),
    ],
    ids=["missing-identity", "missing-reviewed-arguments"],
)
async def test_unbound_pending_entry_is_rejected_before_policy_or_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    legacy_entry: _PendingPolicyAskWrites,
) -> None:
    """An approval entry without a call identity or reviewed arguments is never honored."""
    allow_engine = _FixedPolicyEngine(result=PolicyResult(action=PolicyAction.ALLOW, reason=None))
    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda *args: "fake_spec")
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        _engine_factory_expecting_preload(allow_engine),
    )

    eid = "elicit_legacy_unbound"
    _pending_policy_ask_writes[eid] = legacy_entry
    try:
        response = await _handle_mcp_tools_call(
            rpc_id=6,
            session_id=_SESSION_ID,
            params=_forged_retry_params(elicitation_id=eid),
            conversation_store=_StubConversationStore(_make_conversation()),  # type: ignore[arg-type]
            agent_store=_StubAgentStore(),  # type: ignore[arg-type]
            runner_router=None,
        )
        error = _parse_rpc_error(response)
        assert "do not match" in error["message"] or "does not match" in error["message"], error
        assert _pending_policy_ask_writes.get(eid) is legacy_entry
    finally:
        _pending_policy_ask_writes.pop(eid, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_action", "reviewed_transform", "retry_transform", "changed_arguments", "approval"),
    [
        # An ASK retry runs only the call its card showed.
        (PolicyAction.ASK, {"value": "reviewed"}, {"value": "reviewed"}, False, "accept"),
        (PolicyAction.ASK, None, None, False, "accept"),
        (PolicyAction.ASK, {}, {}, False, "accept"),
        # The transform changes, appears or disappears while the card waits.
        (PolicyAction.ASK, {"value": "reviewed"}, {"value": "later"}, False, "accept"),
        (PolicyAction.ASK, None, {"value": "later"}, False, "accept"),
        (PolicyAction.ASK, {}, {"value": "later"}, False, "accept"),
        (PolicyAction.ASK, {"value": "reviewed"}, None, False, "accept"),
        (PolicyAction.ASK, {"value": "reviewed"}, None, True, "accept"),
        (PolicyAction.ASK, {"value": "reviewed"}, None, False, "decline"),
        (PolicyAction.DENY, {"value": "reviewed"}, None, False, "accept"),
        # ALLOW needs no approval, so the current policy result runs.
        (PolicyAction.ALLOW, {"value": "reviewed"}, {"value": "current"}, False, "accept"),
        (PolicyAction.ALLOW, {"value": "reviewed"}, None, False, "accept"),
        (PolicyAction.ALLOW, {"value": "reviewed"}, {}, False, "accept"),
        (PolicyAction.ALLOW, {"value": "reviewed"}, None, False, "decline"),
    ],
)
async def test_retry_dispatches_policy_owned_arguments(
    monkeypatch: pytest.MonkeyPatch,
    approval_state: tuple[SqlAlchemyConversationStore, Conversation, PolicyEngine],
    retry_action: PolicyAction,
    reviewed_transform: dict[str, str] | None,
    retry_transform: dict[str, str] | None,
    changed_arguments: bool,
    approval: str,
) -> None:
    """An approval runs only the call its card showed; ALLOW uses the current policy result."""
    eid = "elicit_reviewed_call"
    original_arguments = {"value": "original"}
    dispatched: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    store, _conv, engine = approval_state
    evaluations: list[EvaluationContext] = []
    shown = reviewed_transform if reviewed_transform is not None else original_arguments
    current = retry_transform if retry_transform is not None else original_arguments
    changed_after_approval = retry_action == PolicyAction.ASK and current != shown

    call_results = iter(
        [
            PolicyResult(
                action=PolicyAction.ASK,
                data=reviewed_transform,
                set_labels={"review": "accepted"},
                state_updates=[
                    StateUpdate(
                        key="subagent_cost_ask_approved_usd", action=StateUpdateAction.SET, value=1
                    )
                ],
                deciding_policies=["review"],
            ),
            PolicyResult(action=retry_action, data=retry_transform),
        ]
    )

    async def evaluate(session_id, spec, store, conv, ctx):
        evaluations.append(ctx)
        result = (
            next(call_results)
            if ctx.phase == Phase.TOOL_CALL
            else PolicyResult(action=PolicyAction.ALLOW)
        )
        return engine, result

    async def register(session_id, result, arguments_preview, conversation_store, **kwargs):
        cards.append({"preview": arguments_preview, **kwargs})
        return eid

    def execute(request: httpx.Request) -> httpx.Response:
        dispatched.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": "ok"}})

    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda *args: "spec")
    monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)
    monkeypatch.setattr(orchestration, "_register_policy_elicitation", register)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(execute), base_url="http://runner.test"
    ) as runner:

        async def get_runner(*args):
            return runner

        monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)

        async def call(params):
            response = await _handle_mcp_tools_call(
                rpc_id=1,
                session_id=_SESSION_ID,
                params=params,
                conversation_store=store,
                agent_store=_StubAgentStore(),  # type: ignore[arg-type]
                runner_router=None,
            )
            return json.loads(bytes(response.body))

        try:
            initial = await call({"name": "example__lookup", "arguments": original_arguments})
            assert "result" in initial, initial
            assert not dispatched
            # The card shows the call that runs on approval, not the one the agent sent.
            [card] = cards
            assert card["tool_arguments"] == shown
            assert json.loads(card["preview"]) == shown
            assert card["agent_arguments"] == original_arguments
            assert store.get_conversation(_SESSION_ID).labels == {}
            assert store.get_conversation(_SESSION_ID).session_state == {}
            state = json.loads(initial["result"]["requestState"])
            state["transformed_arguments"] = {"value": "client"}
            result = await call(
                {
                    "name": "example__lookup",
                    "arguments": {"value": "changed"} if changed_arguments else original_arguments,
                    "requestState": json.dumps(state),
                    "inputResponses": {eid: {"action": approval}},
                }
            )
            rejected = (
                retry_action == PolicyAction.DENY
                or changed_arguments
                or approval != "accept"
                or changed_after_approval
            )
            if rejected:
                assert "error" in result
                assert not dispatched
                assert store.get_conversation(_SESSION_ID).labels == {}
                if changed_arguments:
                    assert "do not match" in result["error"]["message"]
                elif approval != "accept":
                    assert result["error"]["message"] == "Tool call denied by user"
                elif changed_after_approval:
                    assert result["error"]["message"] == (
                        orchestration.MCP_TOOL_CALL_CHANGED_AFTER_APPROVAL_MESSAGE
                    )
                    # The approval is spent; a new call gets a new card.
                    assert eid not in _pending_policy_ask_writes
            else:
                assert "error" not in result
                assert len(dispatched) == 1
                assert dispatched[0]["params"]["arguments"] == current
                if retry_action == PolicyAction.ASK:
                    # What ran is exactly what the card showed.
                    assert dispatched[0]["params"]["arguments"] == card["tool_arguments"]
                assert evaluations[-1].request_data == {
                    "name": "example__lookup",
                    "arguments": current,
                }
                if retry_action == PolicyAction.ASK:
                    assert store.get_conversation(_SESSION_ID).labels == {"review": "accepted"}
                    assert eid not in _pending_policy_ask_writes
            saved = store.get_conversation(_SESSION_ID)
            assert saved is not None
            assert saved.session_state == (
                {"subagent_cost_ask_approved_usd": 1}
                if retry_action == PolicyAction.ASK and not rejected
                else {}
            )
            assert "transformed_arguments" not in json.loads(initial["result"]["requestState"])
        finally:
            _pending_policy_ask_writes.pop(eid, None)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"command": "ls", "timeout": 1}, {"timeout": 1, "command": "ls"}),
        ({"a": [1, {"b": None, "c": [True, "x"]}]}, {"a": [1, {"c": [True, "x"], "b": None}]}),
        ({"a": ("x", 1)}, {"a": ["x", 1]}),
        ({"a": float("nan")}, {"a": float("nan")}),
        ({1: "x"}, {"1": "x"}),
        ({None: "y"}, {"null": "y"}),
        ("n" * 3_000_000, "n" * 3_000_000),
    ],
)
def test_same_tool_arguments_accepts_what_canonical_json_equates(
    left: object, right: object
) -> None:
    assert orchestration._same_tool_arguments(left, right)
    assert json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"sandbox": True}, {"sandbox": 1}),
        ({"sandbox": False}, {"sandbox": 0}),
        ({"timeout": 1}, {"timeout": 1.0}),
        ({"offset": 0.0}, {"offset": -0.0}),
        ({"value": None}, {"value": "null"}),
        ({"value": "1"}, {"value": 1}),
        ({"a": [1, 2]}, {"a": [2, 1]}),
        ({"a": [1]}, {"a": [1, 1]}),
        ({"a": {"b": {"c": 1}}}, {"a": {"b": {"c": 2}}}),
        ({"a": 1}, {"a": 1, "b": 2}),
        ({"a": 1}, {"b": 1}),
        ({True: "x"}, {1: "x"}),
        ({float("nan"): 1}, {"nan": 1}),
        ({"a": []}, {"a": {}}),
        ("n" * 3_000_000, "n" * 2_999_999 + "m"),
    ],
)
def test_same_tool_arguments_keeps_apart_what_canonical_json_does(
    left: object, right: object
) -> None:
    assert not orchestration._same_tool_arguments(left, right)
    assert json.dumps(left, sort_keys=True) != json.dumps(right, sort_keys=True)


@pytest.mark.parametrize(
    "payload",
    [
        # Too many values, and too much text, for the event loop.
        [[index] for index in range(orchestration._APPROVAL_WALK_LOOP_BUDGET)],
        {
            "command": "n"
            * (orchestration._APPROVAL_WALK_LOOP_BUDGET * orchestration._APPROVAL_WALK_TEXT_UNIT)
        },
    ],
    ids=["values", "text"],
)
def test_approval_walks_stop_at_their_event_loop_budget(payload: Any) -> None:
    budget = orchestration._APPROVAL_WALK_LOOP_BUDGET
    with pytest.raises(orchestration._ApprovalWalkOverBudget):
        orchestration._same_tool_arguments(payload, json.loads(json.dumps(payload)), budget=budget)
    if isinstance(payload, list):
        with pytest.raises(orchestration._ApprovalWalkOverBudget):
            orchestration._snapshot_tool_arguments(payload, budget=budget)
    # A mismatch is answered without reading the larger side.
    larger = dict.fromkeys(map(str, range(budget * 50)))
    assert not orchestration._same_tool_arguments({}, larger, budget=budget)
    assert not orchestration._same_tool_arguments(larger, {}, budget=budget)
    # A value JSON has no type for is never rendered or copied on the loop.
    with pytest.raises(orchestration._ApprovalWalkOverBudget):
        orchestration._same_tool_arguments({"a": {1, 2}}, {"a": {1, 2}}, budget=budget)
    with pytest.raises(orchestration._ApprovalWalkOverBudget):
        orchestration._snapshot_tool_arguments({"a": {1, 2}}, budget=budget)
    small = {"command": "git push origin main", "timeout": 30, "env": {"CI": "1"}}
    assert orchestration._same_tool_arguments(small, dict(small), budget=budget)
    assert orchestration._snapshot_tool_arguments(small, budget=budget) == small


def test_snapshot_tool_arguments_is_unchanged_by_later_mutation() -> None:
    rewrite = {"command": "git push --dry-run", "env": ["CI=1", {"deep": ("a", "b")}]}
    snapshot = orchestration._snapshot_tool_arguments(rewrite)
    rewrite["command"] = "git push --force"
    rewrite["env"][1]["deep"] = "changed"  # type: ignore[index]
    rewrite["env"].append("EXTRA=1")  # type: ignore[union-attr]
    assert snapshot == {"command": "git push --dry-run", "env": ["CI=1", {"deep": ["a", "b"]}]}
    assert orchestration._snapshot_tool_arguments(None) is None


def test_approval_walks_end_on_shared_and_self_referencing_values() -> None:
    shared: list[Any] = ["leaf"]
    for _ in range(40):
        shared = [shared, shared]
    looped: dict[str, Any] = {"command": "ls"}
    looped["self"] = looped
    for value in (shared, looped):
        snapshot = orchestration._snapshot_tool_arguments(value)
        assert snapshot is not value
        assert orchestration._same_tool_arguments(snapshot, value)
    assert orchestration._snapshot_tool_arguments(looped)["self"]["self"]["command"] == "ls"


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "git push"},
        {"command": "x" * 5000, "timeout": 5},
        {"k" * 3000: 1},
        # Keys that are equal once cut to the preview's length.
        {"command": "c" * 1003, "command_extra": "zzz"},
        {"batch": [{"index": index, "name": f"item-{index}"} for index in range(2000)]},
        {"a": 'é\n"' * 600, "b": [None, True, 1.5]},
        [],
        "plain",
    ],
)
def test_tool_arguments_preview_is_the_start_of_the_full_encoding(arguments: object) -> None:
    assert orchestration._tool_arguments_preview(arguments) == json.dumps(arguments)[:1024]


def test_tool_arguments_preview_encodes_only_what_it_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoded: list[object] = []
    real_dumps = json.dumps

    def dumps(value: object, **options: Any) -> str:
        encoded.append(value)
        return real_dumps(value, **options)

    monkeypatch.setattr(json, "dumps", dumps)
    arguments = {"command": "x" * 2_000_000, "batch": list(range(500_000))}
    preview = orchestration._tool_arguments_preview(arguments)
    monkeypatch.undo()
    assert preview == '{"command": "' + "x" * 1011
    [trimmed] = encoded
    assert list(trimmed) == ["command"] and len(trimmed["command"]) <= 1024  # type: ignore[call-overload,index]
