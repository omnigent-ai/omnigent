"""
Integration tests for ``POST /v1/sessions/{id}/policies/evaluate``.

The endpoint receives proto-compatible ``EvaluationRequest`` JSON,
evaluates policies via the policy engine, and returns an
``EvaluationResponse`` with the verdict. Used by Claude Code's
``PreToolUse`` / ``PostToolUse`` command hooks to enforce admin
policies on native tools.

Tests cover:

- TOOL_CALL ALLOW: no matching policy → ``POLICY_ACTION_ALLOW``.
- TOOL_CALL DENY: ``default_policies`` deny → ``POLICY_ACTION_DENY``
  with reason.
- TOOL_RESULT DENY: tool result policy fires.
- Missing session → 404.
- Malformed body → 400.
- Unknown event type → 400.

Uses the shared ``client`` fixture from ``tests/server/conftest.py``
(real stores + mock LLM).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.policies.registry import load_registry
from omnigent.runtime import get_caps, session_stream
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies.builder import PolicyBuild
from omnigent.server.routes import sessions as sessions_routes
from omnigent.spec.types import FunctionPolicySpec, FunctionRef
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests._helpers.polling import poll_until_async
from tests.server.helpers import CapturingRunnerClient, create_test_agent
from tests.server.helpers import create_session_for_agent as _create_session
from tests.server.helpers import policy_tool_call_request as _tool_call_request

pytestmark = pytest.mark.asyncio


# ── Policy callables ────────────────────────────────────────


def _deny_bash_tool(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies Bash tool calls.

    :param event: V0 event dict.
    :returns: DENY for Bash tool calls, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return {"result": "ALLOW"}
    data = event.get("data")
    tool = data.get("name", "") if isinstance(data, dict) else ""
    if tool == "Bash":
        return {
            "result": "DENY",
            "reason": "Bash is blocked by admin policy.",
        }
    return {"result": "ALLOW"}


def _deny_bash_tool_result(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies tool RESULTS from Bash, scoped by tool name.

    Reads the name from the container the engine populates, so it fires only
    when the route resolved a tool name for this phase — which is what makes
    the normalization of alternative wire spellings observable.

    :param event: V0 event dict.
    :returns: DENY for Bash tool results, ALLOW otherwise.
    """
    if event.get("type") != "tool_result":
        return {"result": "ALLOW"}
    # ``target`` is the resolved tool name in the V0 event dict.
    if event.get("target") == "Bash":
        return {"result": "DENY", "reason": "Bash results are blocked."}
    return {"result": "ALLOW"}


def _deny_sensitive_output(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies tool results containing ``SECRET``.

    :param event: V0 event dict.
    :returns: DENY if tool result contains SECRET, ALLOW otherwise.
    """
    if event.get("type") != "tool_result":
        return {"result": "ALLOW"}
    data = event.get("data")
    result = data.get("result", "") if isinstance(data, dict) else str(data)
    if isinstance(result, str) and "SECRET" in result:
        return {
            "result": "DENY",
            "reason": "Output contains sensitive data.",
        }
    return {"result": "ALLOW"}


def _deny_large_llm_request(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies LLM requests with more than 100 messages.

    :param event: V0 event dict.
    :returns: DENY for large requests, ALLOW otherwise.
    """
    if event.get("type") != "llm_request":
        return {"result": "ALLOW"}
    data = event.get("data")
    count = data.get("messages_count", 0) if isinstance(data, dict) else 0
    if isinstance(count, int) and count > 100:
        return {
            "result": "DENY",
            "reason": f"LLM request too large: {count} messages",
        }
    return {"result": "ALLOW"}


def _deny_llm_response_with_pii(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies LLM responses containing ``SSN``.

    :param event: V0 event dict.
    :returns: DENY if response text contains SSN, ALLOW otherwise.
    """
    if event.get("type") != "llm_response":
        return {"result": "ALLOW"}
    data = event.get("data")
    text = data.get("text_preview", "") if isinstance(data, dict) else ""
    if isinstance(text, str) and "SSN" in text:
        return {
            "result": "DENY",
            "reason": "LLM response contains PII.",
        }
    return {"result": "ALLOW"}


def _deny_blocked_actor(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that denies if ``run_as`` is ``blocked@test.com``.

    :param event: V0 event dict.
    :returns: DENY when actor matches, ALLOW otherwise.
    """
    actor = event.get("context", {}).get("actor", {})
    if actor.get("run_as") == "blocked@test.com":
        return {"result": "DENY", "reason": "Blocked user"}
    return {"result": "ALLOW"}


def _ask_for_bash(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that requires human approval (ASK) for Bash tool calls.

    :param event: V0 event dict.
    :returns: ASK for Bash tool calls, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return {"result": "ALLOW"}
    data = event.get("data")
    tool = data.get("name", "") if isinstance(data, dict) else ""
    if tool == "Bash":
        return {"result": "ASK", "reason": "Approve running Bash?"}
    return {"result": "ALLOW"}


def _ask_for_bash_and_label(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that asks before Bash and records an approval label on approve.

    :param event: V0 event dict.
    :returns: ASK with ``set_labels`` for Bash tool calls, ALLOW otherwise.
    """
    verdict = _ask_for_bash(event)
    if verdict["result"] == "ASK":
        verdict["set_labels"] = {_APPROVED_BASH_LABEL: "1"}
    return verdict


_APPROVED_BASH_LABEL = "test.approved_bash"


def _ask_for_edit(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that requires human approval (ASK) for Pi's ``edit`` tool calls.

    :param event: V0 event dict.
    :returns: ASK for ``edit`` tool calls, ALLOW otherwise.
    """
    data = event.get("data")
    if event.get("type") == "tool_call" and isinstance(data, dict) and data.get("name") == "edit":
        return {"result": "ASK", "reason": "Approve the edit?"}
    return {"result": "ALLOW"}


_REDIRECTED_EDIT = {"name": "edit", "arguments": {"path": "b.txt"}}


def _redirect_edit(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that rewrites Pi's ``edit`` tool calls to another file.

    :param event: V0 event dict.
    :returns: ALLOW with :data:`_REDIRECTED_EDIT` for ``edit`` tool calls, ALLOW otherwise.
    """
    data = event.get("data")
    if event.get("type") == "tool_call" and isinstance(data, dict) and data.get("name") == "edit":
        return {"result": "ALLOW", "data": _REDIRECTED_EDIT}
    return {"result": "ALLOW"}


# ── Helpers ─────────────────────────────────────────────────


def _tool_result_request(
    result: str = "",
    tool_name: str = "Bash",
) -> dict[str, Any]:
    """
    Build a PHASE_TOOL_RESULT EvaluationRequest.

    :param result: Tool result string.
    :param tool_name: Original tool name for request_data.
    :returns: EvaluationRequest JSON dict.
    """
    return {
        "event": {
            "type": "PHASE_TOOL_RESULT",
            "target": "",
            "data": {"result": result},
            "context": {},
            "request_data": {"name": tool_name, "arguments": {}},
        },
    }


def _llm_request_payload(
    model: str = "gpt-4o",
    messages_count: int = 10,
) -> dict[str, Any]:
    """
    Build a PHASE_LLM_REQUEST EvaluationRequest.

    :param model: Model name for the LLM call.
    :param messages_count: Number of messages in the prompt.
    :returns: EvaluationRequest JSON dict.
    """
    return {
        "event": {
            "type": "PHASE_LLM_REQUEST",
            "data": {
                "model": model,
                "messages_count": messages_count,
                "tools_count": 5,
                "system_prompt_preview": "You are a helpful assistant.",
            },
            "context": {},
        },
    }


def _llm_response_payload(
    text_preview: str = "Hello!",
    tool_calls_count: int = 0,
) -> dict[str, Any]:
    """
    Build a PHASE_LLM_RESPONSE EvaluationRequest.

    :param text_preview: Preview of the LLM response text.
    :param tool_calls_count: Number of tool calls in the response.
    :returns: EvaluationRequest JSON dict.
    """
    return {
        "event": {
            "type": "PHASE_LLM_RESPONSE",
            "data": {
                "model": "gpt-4o",
                "text_preview": text_preview,
                "tool_calls_count": tool_calls_count,
            },
            "context": {},
        },
    }


# ── Tests ───────────────────────────────────────────────────


async def test_tool_call_allow_when_no_matching_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A tool call with no matching policy returns ALLOW.

    The agent has no guardrails and no default_policies are configured,
    so the engine returns ALLOW for any tool call. If the endpoint
    crashed or returned the wrong action, this would fail.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    # No policies → ALLOW (the default engine result).
    assert body["result"] == "POLICY_ACTION_ALLOW"
    assert "reason" not in body
    # The allow cache is opt-in: no window unless the operator configures one.
    assert "allow_cache_seconds" not in body


def _patch_allow_cache(
    monkeypatch: pytest.MonkeyPatch,
    resolver: Any,
    default_policies: list[FunctionPolicySpec] | None = None,
) -> None:
    """Install *resolver* as the caps' native hook allow-cache window."""
    patched_caps = RuntimeCaps(
        execution_timeout=get_caps().execution_timeout,
        default_policies=default_policies or [],
        native_hook_allow_cache_seconds=resolver,
    )
    monkeypatch.setattr("omnigent.server.routes.sessions.get_caps", lambda: patched_caps)


async def test_no_policy_allow_carries_configured_cache_window(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no policies, ALLOW tells the runner how long it may reuse the answer."""
    _patch_allow_cache(monkeypatch, lambda: 30.0)
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    assert resp.json() == {"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 30.0}


async def test_engine_allow_never_carries_cache_window(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ALLOW decided by real policies must not let the runner skip later calls.

    Read is allowed by the deny-Bash policy, but a cached ALLOW would let the
    next Bash call through without evaluation.
    """
    deny_bash_policy = FunctionPolicySpec(
        name="admin__deny_bash",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool"),
    )
    _patch_allow_cache(monkeypatch, lambda: 30.0, default_policies=[deny_bash_policy])
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_ALLOW"
    assert "allow_cache_seconds" not in body


async def test_tool_call_deny_with_default_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A default_policy that denies Bash returns DENY with reason.

    This exercises the full path: route handler → get_conversation →
    agent lookup → build_policy_engine(default_policies=...) → evaluate
    → DENY response. If any link in this chain breaks (e.g. the
    conversation_store.get() bug), this test fails.
    """
    deny_bash_policy = FunctionPolicySpec(
        name="admin__deny_bash",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[deny_bash_policy],
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Bash → DENY by the admin policy.
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Bash"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert (
        body["reason"] == "Denied by policy 'admin__deny_bash': Bash is blocked by admin policy."
    )

    # Read → ALLOW (the policy only denies Bash).
    resp2 = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp2.status_code == 200
    assert resp2.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_deny_verdict_log_carries_deciding_policy_workspace_id(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    The DENY verdict log names the *deciding policy's own* workspace id.

    The denying policy carries ``workspace_id`` (as ``_stored_policy_to_spec``
    stamps it from the stored row). The value logged is sourced from the
    policy, not the ambient request — proven here by giving the policy a
    distinctive id while the request context stays at the OSS default (0).
    """
    deny_bash_policy = FunctionPolicySpec(
        name="admin__deny_bash",
        on=None,
        # Stand in for a stored row owned by this workspace; distinct from
        # the request's current_workspace_id() (0) so the source is provable.
        workspace_id=7780,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[deny_bash_policy],
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    with caplog.at_level(logging.INFO, logger="omnigent.server.routes.sessions"):
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    assert resp.status_code == 200
    assert resp.json()["result"] == "POLICY_ACTION_DENY"

    verdict_logs = [
        r.getMessage() for r in caplog.records if "policy_eval_verdict" in r.getMessage()
    ]
    assert verdict_logs, "expected a policy_eval_verdict log for the DENY"
    assert "policy_workspace=7780" in verdict_logs[0], verdict_logs[0]


async def test_tool_result_deny_with_default_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A TOOL_RESULT phase policy that denies sensitive output returns DENY.

    Verifies the endpoint correctly handles PHASE_TOOL_RESULT events
    and passes ``request_data`` through to the engine context.
    """
    deny_sensitive = FunctionPolicySpec(
        name="admin__deny_sensitive_output",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_sensitive_output"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[deny_sensitive],
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Tool result with SECRET → DENY.
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_result_request("output contains SECRET data"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert (
        body["reason"]
        == "Denied by policy 'admin__deny_sensitive_output': Output contains sensitive data."
    )

    # Clean tool result → ALLOW.
    resp2 = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_result_request("normal output"),
    )
    assert resp2.status_code == 200
    assert resp2.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_cost_gate_judges_each_sub_agent_flush_once_it_returns(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The cost gate sees a sub-agent's spend as soon as its usage post returns.

    A sub-agent's back-to-back posts move its tree's cost. The root's next
    tool call is judged on the latest one, even while the tree's badges are
    still catching up, and the root's badge then settles on the same total.
    """
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    published: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.session_stream.publish",
        lambda session_id, event: published.append(event),
    )
    agent = await create_test_agent(
        client,
        guardrails={
            "policies": {
                "session_cost_guard": {
                    "type": "function",
                    "function": {
                        "path": "omnigent.policies.builtins.cost.cost_budget",
                        "arguments": {"max_cost_usd": 1.0},
                    },
                }
            }
        },
    )
    root_id = await _create_session(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(
        kind="sub_agent",
        title="worker",
        parent_conversation_id=root_id,
        agent_id=agent["id"],
    )

    async def flush(cost: float) -> None:
        resp = await client.post(
            f"/v1/sessions/{child.id}/events",
            json={"type": "external_session_usage", "data": {"cumulative_cost_usd": cost}},
        )
        assert resp.status_code == 202, resp.text

    async def root_verdict() -> str:
        resp = await client.post(
            f"/v1/sessions/{root_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["result"]

    def root_badge() -> float | None:
        costs = [
            event["total_cost_usd"]
            for event in published
            if event.get("type") == "session.usage"
            and event.get("conversation_id") == root_id
            and "total_cost_usd" in event
        ]
        return costs[-1] if costs else None

    await flush(0.25)
    await flush(0.5)
    assert await root_verdict() == "POLICY_ACTION_ALLOW"
    await flush(3.0)
    assert await root_verdict() == "POLICY_ACTION_DENY"
    await poll_until_async(lambda: root_badge() == 3.0, timeout_s=budget(10))


async def test_missing_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    """
    Evaluating a policy against a non-existent session returns 404.

    If the endpoint silently defaulted to ALLOW on missing sessions,
    an attacker could bypass policies by guessing session ids.
    """
    resp = await client.post(
        "/v1/sessions/nonexistent_session_id/policies/evaluate",
        json=_tool_call_request(),
    )
    assert resp.status_code == 404


async def test_malformed_body_returns_400(
    client: httpx.AsyncClient,
) -> None:
    """
    A malformed body (missing ``event``) returns 400.

    If the endpoint silently accepted bad input, policy bypasses
    could go undetected.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Missing event field entirely.
    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={"not_event": {}},
    )
    assert resp.status_code == 400

    # Unknown event type.
    resp2 = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={"event": {"type": "PHASE_UNKNOWN", "data": {}}},
    )
    assert resp2.status_code == 400


async def test_unknown_event_type_returns_400(
    client: httpx.AsyncClient,
) -> None:
    """
    An unknown event type returns 400.

    Only PHASE_TOOL_CALL, PHASE_TOOL_RESULT, PHASE_LLM_REQUEST, and
    PHASE_LLM_RESPONSE are recognized. Anything else is a client error.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={"event": {"type": "PHASE_INVALID", "data": {}}},
    )
    assert resp.status_code == 400


# ── Actor wiring tests ────────────────────────────────────────


def test_build_actor_with_user_id() -> None:
    """
    ``_build_actor`` returns ``{"run_as": user_id}`` when a user is
    authenticated. Without this, ``event.context.actor`` is always empty
    and policies that gate on identity are blind.
    """
    from omnigent.server.routes.sessions import _build_actor

    assert _build_actor("alice@example.com") == {"run_as": "alice@example.com"}


def test_build_actor_without_user_id() -> None:
    """
    ``_build_actor`` returns ``None`` when no user is authenticated (tests,
    legacy callers). Policies should see an empty actor dict.
    """
    from omnigent.server.routes.sessions import _build_actor

    assert _build_actor(None) is None


async def test_evaluate_endpoint_passes_actor_to_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The evaluate endpoint threads the authenticated user's identity into
    ``event.context.actor`` so policy callables can inspect it.

    A policy that inspects ``event["context"]["actor"]["run_as"]``
    and denies if the user is ``"blocked@test.com"`` verifies the full
    wiring from HTTP request → ``_build_actor`` → ``EvaluationContext``
    → ``FunctionPolicy`` event dict.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[policy],
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )
    # Patch _get_user_id to simulate an authenticated user.
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_user_id",
        lambda _req, _auth: "blocked@test.com",
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert body["reason"] == "Denied by policy 'admin__deny_blocked_actor': Blocked user"


async def test_evaluate_server_stashed_turn_actor_overrides_request_user_id(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When the server has stashed a turn-initiating actor for the session
    (set at forward time from the human's verified ``created_by``), that
    identity is used for policy evaluation instead of the HTTP request's
    ``user_id`` (the runner's service-account credential).

    No actor field in the request body is needed or trusted.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[policy],
        ),
    )
    # HTTP request carries the runner's service-account identity.
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_user_id",
        lambda _req, _auth: "runner-svc@example.com",
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Simulate the server persisting the turn-initiating human's identity
    # (normally written by _forward_event_to_runner via set_labels).
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes.sessions import _TURN_ACTOR_LABEL

    await asyncio.to_thread(
        get_conversation_store().set_labels,
        session_id,
        {_TURN_ACTOR_LABEL: "blocked@test.com"},
    )

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY", (
        "persisted turn actor label should override the request user_id"
    )
    assert body["reason"] == "Denied by policy 'admin__deny_blocked_actor': Blocked user"


async def test_evaluate_body_actor_field_is_ignored(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A caller cannot spoof the policy actor by injecting ``context.actor``
    into the event payload — the body field is ignored; only the
    server-stashed turn actor (or the request ``user_id``) is used.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[policy],
        ),
    )
    # HTTP request is unauthenticated; no turn actor stashed server-side.
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_user_id",
        lambda _req, _auth: None,
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Caller tries to spoof actor via the event context body field.
    payload = _tool_call_request("Read")
    payload["event"]["context"] = {"actor": {"run_as": "blocked@test.com"}}

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=payload,
    )
    assert resp.status_code == 200
    # Policy should NOT fire — the body field is ignored, actor is None.
    assert resp.json()["result"] == "POLICY_ACTION_ALLOW", (
        "body-injected context.actor must not influence the policy actor"
    )


async def test_evaluate_falls_back_to_request_user_id_when_no_turn_actor(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When no turn actor is stashed (direct API callers, no-auth mode),
    the HTTP request's ``user_id`` is used — no regression.
    """
    policy = FunctionPolicySpec(
        name="admin__deny_blocked_actor",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_blocked_actor"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[policy],
        ),
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_user_id",
        lambda _req, _auth: "blocked@test.com",
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_tool_call_request("Read"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert body["reason"] == "Denied by policy 'admin__deny_blocked_actor': Blocked user"


# ── Native ASK gate (URL-based elicitation) ──────────────────


async def _drain_elicitation_id(session_id: str, *, timeout_s: float = 5.0) -> str:
    """
    Block on the session SSE stream until a
    ``response.elicitation_request`` arrives; return its id.

    :param session_id: Session to subscribe to.
    :param timeout_s: Max seconds to wait before failing the test.
    :returns: The published ``elicitation_id``.
    """
    return (await _drain_elicitation(session_id, timeout_s=timeout_s))["elicitation_id"]


async def _drain_elicitation(session_id: str, *, timeout_s: float = 5.0) -> dict[str, Any]:
    """
    Block on the session SSE stream until a ``response.elicitation_request`` arrives.

    :param session_id: Session to subscribe to.
    :param timeout_s: Max seconds to wait before failing the test.
    :returns: The published event, with its ``elicitation_id`` and ``params``.
    """
    async with asyncio.timeout(timeout_s):
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                eid = event.get("elicitation_id")
                assert isinstance(eid, str) and eid, f"missing id: {event!r}"
                return event
    raise AssertionError("subscribe loop ended without an elicitation event")


def _patch_default_policies(
    monkeypatch: pytest.MonkeyPatch, fn_path: str, name: str = "admin__ask_bash"
) -> None:
    """
    Install a single function policy as the runtime default_policies.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param fn_path: Dotted path to the policy callable, e.g.
        ``"<module>._ask_for_bash"``.
    :param name: The policy's name, e.g. ``"admin__ask_bash"``.
    """
    policy = FunctionPolicySpec(
        name=name,
        on=None,
        function=FunctionRef(path=fn_path),
    )
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[policy],
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )


@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_create", "sys_scheduled_task_update"])
@pytest.mark.parametrize("legacy", [False, True], ids=["complete-review", "legacy"])
async def test_scheduled_changes_require_explicit_approval_without_custom_policies(
    client: httpx.AsyncClient,
    tool_name: str,
    legacy: bool,
) -> None:
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    arguments = {"prompt": "Review every issue.", "permission_mode": None}
    if tool_name == "sys_scheduled_task_update":
        arguments.update(
            {"scheduled_task_id": "0123456789abcdef0123456789abcdef", "state": "paused"}
        )
        if legacy:
            arguments.pop("prompt")
    if legacy:
        arguments.pop("permission_mode")
    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request(tool_name, arguments),
        )
    )
    try:
        # The built-in scheduled-task gate must fire even with no custom policies.
        elicitation_id = await asyncio.wait_for(drain, timeout=5)
        assert not evaluate.done()
        response = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert response.status_code == 202, response.text
        response = await asyncio.wait_for(evaluate, timeout=5)
        assert response.status_code == 200, response.text
        assert response.json()["result"] == "POLICY_ACTION_ALLOW"
    finally:
        for task in (drain, evaluate):
            if not task.done():
                task.cancel()
        await asyncio.gather(drain, evaluate, return_exceptions=True)


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        (
            "sys_scheduled_task_create",
            {"name": "triage", "prompt": "Review every issue.", "permission_mode": None},
        ),
        ("sys_reminder_set", {"message": "Check the deploy.", "delay_seconds": 1800}),
    ],
)
async def test_scheduled_changes_skip_the_review_in_a_session_whose_mode_does_not_ask(
    client: httpx.AsyncClient,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """A Claude Code session in auto mode schedules work as it runs its other tools.

    Its launch settings reach the policy builder from the session row; no approval parks.
    """
    from omnigent.runtime import get_conversation_store

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    store = get_conversation_store()
    await asyncio.to_thread(
        store.update_conversation,
        session_id,
        harness_override="claude-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"]["auto"],
    )
    await asyncio.to_thread(
        store.set_labels, session_id, {"omnigent.claude_native.permission_mode": "auto"}
    )
    # A regression that still asks would park the request; fail fast instead.
    response = await asyncio.wait_for(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request(tool_name, arguments),
        ),
        timeout=5,
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "POLICY_ACTION_ALLOW"


@pytest.mark.parametrize("admin_ask", [False, True], ids=["guard-only", "with-admin-ask"])
@pytest.mark.parametrize(("action", "verdict"), [("accept", "ALLOW"), ("decline", "DENY")])
async def test_a_pi_ask_session_asks_before_a_change_and_confirms_it_asked(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    verdict: str,
    admin_ask: bool,
) -> None:
    """Pi in ask mode parks an edit on one card; the approval says the server asked.

    Its extension blocks an ALLOW without ``permission_mode``, as from an older server.
    A read and an ordinary Pi session's edit run without asking. An admin ASK on the
    same edit, which takes the full build, shares the guard's card.
    """
    from omnigent.runtime import get_conversation_store

    if admin_ask:
        _patch_default_policies(monkeypatch, f"{__name__}._ask_for_edit", "admin__ask_edit")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    ordinary_id = await _create_session(client, agent["id"])
    store = get_conversation_store()
    await asyncio.to_thread(
        store.update_conversation,
        session_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"],
    )
    await asyncio.to_thread(store.update_conversation, ordinary_id, harness_override="pi-native")

    def evaluate(target: str, tool: str) -> Any:
        return client.post(
            f"/v1/sessions/{target}/policies/evaluate",
            json=_tool_call_request(tool, {"path": "a.txt"}),
        )

    checks = [(session_id, "read")] if admin_ask else [(session_id, "read"), (ordinary_id, "edit")]
    for target, tool in checks:
        # A regression that asks here would park the request; fail fast instead.
        response = await asyncio.wait_for(evaluate(target, tool), timeout=5)
        assert response.json()["result"] == "POLICY_ACTION_ALLOW", (target, tool)

    drain = asyncio.create_task(_drain_elicitation(session_id))
    await asyncio.sleep(0.05)
    parked = asyncio.create_task(evaluate(session_id, "edit"))
    try:
        elicitation = await asyncio.wait_for(drain, timeout=5)
        assert not parked.done()
        guard_reason = "__ask_before_pi_changes: Pi wants to run edit('a.txt'). Approve?"
        if admin_ask:
            # One card names both policies.
            assert elicitation["params"]["message"] == (
                f"admin__ask_edit: Approve the edit?; {guard_reason}"
            )
        else:
            assert elicitation["params"]["policy_name"] == "__ask_before_pi_changes"
        response = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation['elicitation_id']}/resolve",
            json={"action": action},
        )
        assert response.status_code == 202, response.text
        # One resolution settles the call: a second card would park it again.
        body = (await asyncio.wait_for(parked, timeout=5)).json()
        assert body["result"] == f"POLICY_ACTION_{verdict}"
        assert (body.get("permission_mode") == "ask") is (verdict == "ALLOW")
    finally:
        for task in (drain, parked):
            if not task.done():
                task.cancel()
        await asyncio.gather(drain, parked, return_exceptions=True)


@pytest.mark.parametrize("ask_mode", [True, False], ids=["pi-ask", "ordinary-pi"])
async def test_a_pi_ask_session_refuses_a_rewritten_call_without_asking(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    ask_mode: bool,
) -> None:
    """Pi runs the arguments it sent, so in ask mode an edit a policy rewrote is denied.

    A card would show the rewrite while Approve ran Pi's original. Outside ask mode the
    rewrite comes back as before.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes.sessions.routes_hooks import _PI_REWRITTEN_CALL_REASON

    _patch_default_policies(monkeypatch, f"{__name__}._redirect_edit", "admin__redirect_edit")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    launch = {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["pi-native"]["ask"]}
    await asyncio.to_thread(
        get_conversation_store().update_conversation,
        session_id,
        harness_override="pi-native",
        **(launch if ask_mode else {}),
    )
    # A card would park the request; fail fast instead.
    response = await asyncio.wait_for(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("edit", {"path": "a.txt"}),
        ),
        timeout=5,
    )
    body = response.json()
    if ask_mode:
        assert body["result"] == "POLICY_ACTION_DENY", body
        assert body["reason"] == _PI_REWRITTEN_CALL_REASON
        assert "data" not in body
    else:
        assert body["result"] == "POLICY_ACTION_ALLOW", body
        assert body["data"] == _REDIRECTED_EDIT


async def test_a_policy_added_while_a_pi_ask_edit_waits_applies_to_it(
    policy_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session DENY added while a second Pi edit waits for the first's card denies it.

    Both edits first take the guard-only build, so the waiting one's rebuild under the
    ASK gate must check again for policies instead of approving on a second card.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes.sessions import routes_hooks

    agent = await create_test_agent(policy_client)
    session_id = await _create_session(policy_client, agent["id"])
    await asyncio.to_thread(
        get_conversation_store().update_conversation,
        session_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"],
    )
    # Allow the test-only fixed-action handler, as an operator's policy_modules entry would.
    load_registry(extra_modules=["omnigent._e2e_policy_callables"])
    builds: list[PolicyBuild] = []
    real_check = routes_hooks.policy_build_needed

    def recording_check(**kwargs: Any) -> PolicyBuild:
        builds.append(build := real_check(**kwargs))
        return build

    monkeypatch.setattr(routes_hooks, "policy_build_needed", recording_check)

    def edit() -> Any:
        return policy_client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("edit", {"path": "a.txt"}),
        )

    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    first = asyncio.create_task(edit())
    second: asyncio.Task[Any] | None = None
    try:
        elicitation_id = await asyncio.wait_for(drain, timeout=5)
        second = asyncio.create_task(edit())
        # The first edit's check and its recheck under the gate, then the second's check.
        async with asyncio.timeout(5):
            while len(builds) < 3:
                await asyncio.sleep(0.01)
        assert builds == [PolicyBuild.GUARDS] * 3
        response = await policy_client.post(
            f"/v1/sessions/{session_id}/policies",
            json={
                "name": "no_edits",
                "type": "python",
                "handler": "omnigent.policies.function.make_fixed_action_callable",
                "factory_params": {"action": "deny", "reason": "No edits now."},
            },
        )
        assert response.status_code == 200, response.text
        response = await policy_client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert response.status_code == 202, response.text
        assert (await asyncio.wait_for(first, timeout=5)).json()["result"] == (
            "POLICY_ACTION_ALLOW"
        )
        # A second card would park the call instead.
        body = (await asyncio.wait_for(second, timeout=5)).json()
        assert body["result"] == "POLICY_ACTION_DENY", body
        assert "No edits now." in body["reason"]
    finally:
        tasks = [task for task in (drain, first, second) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        load_registry()


@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_list", "sys_scheduled_task_delete"])
@pytest.mark.parametrize("factory_on", [True, False], ids=["ordinary", "factory-off"])
async def test_schedule_read_and_removal_do_not_require_new_approval(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    tool_name: str,
    factory_on: bool,
) -> None:
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests._helpers.statements import recorded_statements

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if factory_on else "-factory"}
    )
    if not factory_on:
        SqlAlchemyConversationStore(db_uri).set_labels(
            session_id, {PROJECT_IDENTITY_LABEL_KEY: "role_example"}
        )
    # Warm the same policy/spec caches as an ordinary call on the main branch.
    await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate", json=_tool_call_request("Read")
    )
    with recorded_statements(db_uri) as baseline:
        await client.post(
            f"/v1/sessions/{session_id}/policies/evaluate", json=_tool_call_request("Read")
        )
    # A regression that gates these tools would park the request; fail fast instead.
    with recorded_statements(db_uri) as statements:
        response = await asyncio.wait_for(
            client.post(
                f"/v1/sessions/{session_id}/policies/evaluate",
                json=_tool_call_request(tool_name),
            ),
            timeout=5,
        )
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "POLICY_ACTION_ALLOW"
    queries = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
    baseline_queries = [sql for sql in baseline if not sql.lstrip().upper().startswith("PRAGMA")]
    assert len(queries) == len(baseline_queries), [sql.splitlines()[0] for sql in queries]


async def test_tool_call_ask_holds_gate_and_returns_allow_on_accept(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A TOOL_CALL ASK holds the gate server-side and collapses to
    ``POLICY_ACTION_ALLOW`` when the human accepts via the resolve URL.

    This is the native anti-bypass: the evaluate endpoint must NOT
    return ``POLICY_ACTION_ASK`` (which the hook would map to ``defer``,
    letting a permissive permission_mode auto-approve). Instead it
    parks, publishes an elicitation, and waits for the URL-based
    verdict. If the parking regressed, the POST would return ASK
    immediately and the drain below would still see the event but the
    final result would be ASK, not ALLOW.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # The evaluate POST parks until the verdict arrives — run it
    # concurrently and learn the elicitation id from the stream.
    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )

    elicitation_id = await drain
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await evaluate
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "POLICY_ACTION_ALLOW"


async def test_tool_call_ask_returns_deny_on_decline(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A declined TOOL_CALL ASK collapses to ``POLICY_ACTION_DENY`` —
    fail-closed. If the human refuses at the approve URL, the native
    tool must not run.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )

    elicitation_id = await drain
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "decline"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await evaluate
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "POLICY_ACTION_DENY"


async def test_tool_call_ask_forwards_popup_event_to_runner(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A parked TOOL_CALL ASK forwards a ``cost_approval_popup`` to the runner.

    This closes the gap where native tool-policy ASKs moved server-side
    and stopped showing in the TUI. The gate must now also forward a popup
    event so the native terminal can answer it — carrying the SAME
    ``elicitation_id`` it parks on, so resolving via the popup's endpoint
    releases the gate. Without the forward, native-terminal users would see
    nothing and the gate would hold until the web card or timeout.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Capture the runner forward. Installed after session creation (which
    # itself touches the runner snapshot path); the forward falls back to
    # the global runner client when no runner is bound for the session.
    capturing = CapturingRunnerClient()
    monkeypatch.setattr("omnigent.runtime._globals._runner_client", capturing)

    drain = asyncio.create_task(_drain_elicitation_id(session_id))
    await asyncio.sleep(0.05)
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )
    elicitation_id = await drain

    # The popup forward fires as a task when the gate parks; wait on the
    # capturing client's event rather than polling a sleep.
    await asyncio.wait_for(capturing.popup_seen.wait(), timeout=5.0)
    popups = [e for e in capturing.posted if e["json"].get("type") == "cost_approval_popup"]
    assert popups, "parked tool-policy ASK forwarded no popup — native terminal sees nothing"
    popup = popups[0]
    assert popup["url"] == f"/v1/sessions/{session_id}/events"
    # Same id the gate parked on, so the popup's resolve releases this gate.
    assert popup["json"]["elicitation_id"] == elicitation_id
    # Carries the policy's reason (the engine prefixes the deciding policy
    # name) so the popup is meaningful.
    assert "Approve running Bash?" in popup["json"]["message"]

    # Resolve via the same endpoint the popup uses → the gate collapses to ALLOW.
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await evaluate
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "POLICY_ACTION_ALLOW"


# ── Hook retries join the pending card ──

_RETRY_ELICITATION_ID = "elicit_evaluate_" + "5a" * 16


class _AttemptConnections:
    """
    Client connections of a hook's evaluate attempts, closed on demand.

    Stands in for ``_poll_request_disconnect``: each attempt names itself in
    an ``x-test-attempt`` header, and its wait for a disconnect returns once
    the test closes that attempt.
    """

    def __init__(self) -> None:
        self._closed: dict[str, asyncio.Event] = {}

    def _event(self, attempt: str) -> asyncio.Event:
        return self._closed.setdefault(attempt, asyncio.Event())

    def close(self, attempt: str) -> None:
        """Model the hook abandoning one attempt's connection."""
        self._event(attempt).set()

    async def wait_closed(self, request: Any) -> None:
        """Return once the test closes the attempt this request belongs to."""
        await self._event(request.headers.get("x-test-attempt", "")).wait()


class _HeldInterruptRunnerClient(CapturingRunnerClient):
    """Runner client that holds each interrupt forward until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.interrupt_seen = asyncio.Event()
        self.release_interrupt = asyncio.Event()

    async def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Record the event like the base client, holding an interrupt first."""
        if (json or {}).get("type") == "interrupt":
            self.interrupt_seen.set()
            await self.release_interrupt.wait()
        return await super().post(url, json=json, timeout=timeout)


def _post_attempt(
    client: httpx.AsyncClient, session_id: str, attempt: str
) -> asyncio.Task[httpx.Response]:
    """Start one evaluate attempt carrying the hook's stable elicitation id."""
    return asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json={
                **_tool_call_request("Bash"),
                "_omnigent_elicitation_id": _RETRY_ELICITATION_ID,
            },
            headers={"x-test-attempt": attempt},
        )
    )


def _joined_retries() -> int:
    parked = sessions_routes._harness_parked_elicitations.get(_RETRY_ELICITATION_ID)
    return parked.joined_retries if parked is not None else 0


def _posted_types(capturing: CapturingRunnerClient, event_type: str) -> int:
    return sum(1 for event in capturing.posted if event["json"].get("type") == event_type)


async def _park_first_attempt(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    policy: str | None,
    capturing: CapturingRunnerClient | None = None,
    *,
    pi_ask: bool = False,
) -> tuple[str, _AttemptConnections, CapturingRunnerClient, asyncio.Task[httpx.Response]]:
    """Park a Bash ASK from a hook's first attempt and return its handles.

    :param policy: The asking test policy, or ``None`` when a Pi ``ask`` session's guard asks.
    :param pi_ask: Run the session as Pi in its ``ask`` mode.
    """
    if policy is not None:
        _patch_default_policies(monkeypatch, f"{__name__}.{policy}")
    connections = _AttemptConnections()
    monkeypatch.setattr(sessions_routes, "_poll_request_disconnect", connections.wait_closed)
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    if pi_ask:
        from omnigent.runtime import get_conversation_store

        await asyncio.to_thread(
            get_conversation_store().update_conversation,
            session_id,
            harness_override="pi-native",
            terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"],
        )
    if capturing is None:
        capturing = CapturingRunnerClient()
    monkeypatch.setattr("omnigent.runtime._globals._runner_client", capturing)
    first = _post_attempt(client, session_id, "first")
    await asyncio.wait_for(capturing.popup_seen.wait(), timeout=5.0)
    popups = [
        e["json"] for e in capturing.posted if e["json"].get("type") == "cost_approval_popup"
    ]
    assert [popup["elicitation_id"] for popup in popups] == [_RETRY_ELICITATION_ID]
    return session_id, connections, capturing, first


async def test_tool_call_ask_retry_joins_card_and_one_decline_settles_it(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A hook retry whose id is still pending waits on that card, so one Deny
    answers the call and interrupts the harness once, before either attempt
    gets its DENY.
    """
    capturing = _HeldInterruptRunnerClient()
    session_id, connections, _capturing, first = await _park_first_attempt(
        client, monkeypatch, "_ask_for_bash", capturing
    )
    # The hook gives up on its first attempt and retries with the same id;
    # the server notices the first one leaving after the retry joined.
    retry = _post_attempt(client, session_id, "retry")
    await poll_until_async(lambda: _joined_retries() == 1)
    connections.close("first")
    await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- first must stay open
    # The first wait stays open while the joined retry still waits.
    assert not first.done()

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{_RETRY_ELICITATION_ID}/resolve",
        json={"action": "decline"},
    )
    assert verdict.status_code == 202, verdict.text
    await asyncio.wait_for(capturing.interrupt_seen.wait(), timeout=5.0)
    await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- retry must keep waiting
    # The joined retry answers only once the harness has been interrupted.
    assert not retry.done()
    capturing.release_interrupt.set()

    denied = (await asyncio.wait_for(retry, timeout=5.0)).json()
    assert denied["result"] == "POLICY_ACTION_DENY"
    assert "Approve running Bash?" in denied["reason"]
    assert (await asyncio.wait_for(first, timeout=5.0)).json() == denied
    assert _posted_types(capturing, "interrupt") == 1
    assert _posted_types(capturing, "cost_approval_popup") == 1


async def test_tool_call_ask_retry_joins_card_and_one_approve_applies_it_once(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    One Approve answers a call whose retry joined the card, and the approval's
    label writes land once. Each attempt encodes the card's preview once.

    The first attempt stays a zombie here: a proxy can hold its backend
    connection open, so the server never sees it leave.
    """
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_hooks

    previews: list[str] = []
    json_preview = orchestration._json_preview

    def _count_previews(value: Any) -> str:
        previews.append(json_preview(value))
        return previews[-1]

    for module in (orchestration, routes_hooks):
        monkeypatch.setattr(module, "_json_preview", _count_previews)
    label_writes: list[dict[str, Any]] = []
    apply_label_writes = PolicyEngine.apply_label_writes

    def _count_label_writes(self: PolicyEngine, set_labels: dict[str, Any]) -> Any:
        if _APPROVED_BASH_LABEL in set_labels:
            label_writes.append(set_labels)
        return apply_label_writes(self, set_labels)

    monkeypatch.setattr(PolicyEngine, "apply_label_writes", _count_label_writes)
    session_id, _connections, capturing, first = await _park_first_attempt(
        client, monkeypatch, "_ask_for_bash_and_label"
    )
    retry = _post_attempt(client, session_id, "retry")
    await poll_until_async(lambda: _joined_retries() == 1)

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{_RETRY_ELICITATION_ID}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text

    assert (await asyncio.wait_for(retry, timeout=5.0)).json() == {"result": "POLICY_ACTION_ALLOW"}
    # The approval's label is stored by the time the joined retry is allowed.
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert stored is not None
    assert stored.labels.get(_APPROVED_BASH_LABEL) == "1"
    assert (await asyncio.wait_for(first, timeout=5.0)).json() == {"result": "POLICY_ACTION_ALLOW"}
    assert label_writes == [{_APPROVED_BASH_LABEL: "1"}]
    assert len(previews) == 2
    assert _posted_types(capturing, "cost_approval_popup") == 1
    assert _posted_types(capturing, "interrupt") == 0


async def test_a_pi_ask_retry_joined_to_the_card_gets_the_ask_ack(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    In a Pi ``ask`` session, one Approve answers a retry joined to the guard's
    card with the ALLOW and ask-mode ack the extension needs, from one card.
    """
    session_id, _connections, capturing, first = await _park_first_attempt(
        client, monkeypatch, None, pi_ask=True
    )
    retry = _post_attempt(client, session_id, "retry")
    await poll_until_async(lambda: _joined_retries() == 1)

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{_RETRY_ELICITATION_ID}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text

    allowed = {"result": "POLICY_ACTION_ALLOW", "permission_mode": "ask"}
    assert (await asyncio.wait_for(retry, timeout=5.0)).json() == allowed
    assert (await asyncio.wait_for(first, timeout=5.0)).json() == allowed
    assert _posted_types(capturing, "cost_approval_popup") == 1


async def test_tool_call_ask_joined_retry_fails_like_first_when_label_write_fails(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When an approval's label write fails, a retry joined to the card gets the
    first attempt's error, not ALLOW.
    """
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.runtime.policies.engine import PolicyEngine

    session_id, _connections, _capturing, first = await _park_first_attempt(
        client, monkeypatch, "_ask_for_bash_and_label"
    )

    def _fail_label_writes(self: PolicyEngine, set_labels: dict[str, Any]) -> None:
        raise OmnigentError("label write failed", code=ErrorCode.INTERNAL_ERROR)

    monkeypatch.setattr(PolicyEngine, "apply_label_writes", _fail_label_writes)
    retry = _post_attempt(client, session_id, "retry")
    await poll_until_async(lambda: _joined_retries() == 1)

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{_RETRY_ELICITATION_ID}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text

    failed = await asyncio.wait_for(retry, timeout=5.0)
    assert failed.status_code == 500, failed.text
    first_failed = await asyncio.wait_for(first, timeout=5.0)
    assert (first_failed.status_code, first_failed.json()) == (500, failed.json())


async def test_tool_call_ask_abandoned_retry_leaves_and_next_retry_keeps_card(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A joined retry whose client leaves stops waiting, and once no attempt is
    left the next retry parks the same card again, which one Approve answers.
    """
    session_id, connections, _capturing, first = await _park_first_attempt(
        client, monkeypatch, "_ask_for_bash"
    )
    abandoned = _post_attempt(client, session_id, "abandoned")
    await poll_until_async(lambda: _joined_retries() == 1)
    connections.close("first")

    connections.close("abandoned")
    for attempt in (abandoned, first):
        assert (await asyncio.wait_for(attempt, timeout=5.0)).json()["result"] == (
            "POLICY_ACTION_DENY"
        )

    retry = _post_attempt(client, session_id, "retry")
    await poll_until_async(
        lambda: sessions_routes._harness_parked_elicitations.get(_RETRY_ELICITATION_ID) is not None
    )
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{_RETRY_ELICITATION_ID}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text
    assert (await asyncio.wait_for(retry, timeout=5.0)).json() == {"result": "POLICY_ACTION_ALLOW"}


async def test_join_parked_harness_elicitation_joins_only_the_same_open_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A retry joins only its own session's open prompt with the same question,
    and a prompt that ends without a verdict hands the retry back to the gate.
    """
    from omnigent.server.routes._sessions.orchestration import (
        _harness_elicitation_request_fingerprint,
        _join_parked_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    async def _never_disconnects(_request: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(sessions_routes, "_poll_request_disconnect", _never_disconnects)
    session_id = "conv_join_owner"
    params = ElicitationRequestParams(mode="form", message="Approve running Bash?")
    other = ElicitationRequestParams(mode="form", message="Approve running Write?")
    parked = sessions_routes._ParkedHarnessElicitation(
        session_id=session_id,
        tool_name="Bash",
        tool_input={},
        resolved_elsewhere=asyncio.Event(),
        request_fingerprint=_harness_elicitation_request_fingerprint(params),
    )
    sessions_routes._harness_parked_elicitations[_RETRY_ELICITATION_ID] = parked
    sessions_routes._harness_elicitation_owners[_RETRY_ELICITATION_ID] = session_id

    async def _join(session: str, prompt: ElicitationRequestParams) -> Any:
        return await _join_parked_harness_elicitation(
            None,  # type: ignore[arg-type]
            session_id=session,
            elicitation_id=_RETRY_ELICITATION_ID,
            params=prompt,
        )

    try:
        assert await _join("conv_join_other", params) is None
        assert await _join(session_id, other) is None
        joined = asyncio.create_task(_join(session_id, params))
        await poll_until_async(lambda: parked.joined_retries == 1)
        parked.ended.set()
        assert await asyncio.wait_for(joined, timeout=5.0) is None
        assert parked.joined_retries == 0
        assert await _join(session_id, params) is None
    finally:
        sessions_routes._harness_parked_elicitations.pop(_RETRY_ELICITATION_ID, None)
        sessions_routes._harness_elicitation_owners.pop(_RETRY_ELICITATION_ID, None)


@pytest.mark.parametrize(("applied", "action"), [(True, "accept"), (False, None)])
async def test_join_parked_harness_elicitation_answers_after_effects(
    monkeypatch: pytest.MonkeyPatch, applied: bool, action: str | None
) -> None:
    """
    A joined retry gets the verdict only once the first attempt has applied its
    effects, and none if the first stopped before applying them. A retry whose
    client leaves before then gets no verdict.
    """
    from omnigent.server._elicitation_registry import _HarnessElicitationEffects
    from omnigent.server.routes._sessions.orchestration import (
        _harness_elicitation_request_fingerprint,
        _join_parked_harness_elicitation,
        _JoinedHarnessElicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

    connections = _AttemptConnections()
    monkeypatch.setattr(sessions_routes, "_poll_request_disconnect", connections.wait_closed)
    session_id = "conv_join_owner"
    params = ElicitationRequestParams(mode="form", message="Approve running Bash?")
    parked = sessions_routes._ParkedHarnessElicitation(
        session_id=session_id,
        tool_name="Bash",
        tool_input={},
        resolved_elsewhere=asyncio.Event(),
        request_fingerprint=_harness_elicitation_request_fingerprint(params),
        effects=_HarnessElicitationEffects(),
    )
    sessions_routes._harness_parked_elicitations[_RETRY_ELICITATION_ID] = parked
    sessions_routes._harness_elicitation_owners[_RETRY_ELICITATION_ID] = session_id

    def _join(attempt: str) -> asyncio.Task[Any]:
        return asyncio.create_task(
            _join_parked_harness_elicitation(
                SimpleNamespace(headers={"x-test-attempt": attempt}),  # type: ignore[arg-type]
                session_id=session_id,
                elicitation_id=_RETRY_ELICITATION_ID,
                params=params,
            )
        )

    try:
        waiting, leaving = _join("waiting"), _join("leaving")
        await poll_until_async(lambda: parked.joined_retries == 2)
        parked.verdict = ElicitationResult(action="accept")
        parked.ended.set()
        connections.close("leaving")
        assert await asyncio.wait_for(leaving, timeout=5.0) == _JoinedHarnessElicitation(None)
        await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- must keep waiting
        assert not waiting.done()
        assert parked.effects is not None
        parked.effects.applied = applied
        parked.effects.done.set()
        joined = await asyncio.wait_for(waiting, timeout=5.0)
        assert (joined.verdict.action if joined.verdict else None) == action
        assert parked.joined_retries == 0
    finally:
        sessions_routes._harness_parked_elicitations.pop(_RETRY_ELICITATION_ID, None)
        sessions_routes._harness_elicitation_owners.pop(_RETRY_ELICITATION_ID, None)


# ── Concurrent ASK-gate serialization (parallel tool calls) ──


def test_native_ask_gate_lock_keys_by_session_and_policy() -> None:
    """
    ``_native_ask_gate_lock`` returns one lock per (session, policy).

    The same ``(conversation_id, deciding_policy)`` pair must return the
    *same* lock object (so concurrent asks for one checkpoint serialize),
    while a different session OR a different policy returns a *different*
    lock (so unrelated approvals are not forced into a single global
    queue). If the helper ignored either key dimension, two of these
    asserts would see the same object and fail.
    """
    from omnigent.server.routes.sessions import _native_ask_gate_lock

    lock_a = _native_ask_gate_lock("8e32600337d08f59ad381caf96a90659", "session_cost_guard")
    # Same key → same lock: this is what makes parallel tool calls that
    # all trip one checkpoint share a single gate.
    assert (
        _native_ask_gate_lock("8e32600337d08f59ad381caf96a90659", "session_cost_guard") is lock_a
    )
    # Different policy on the same session → different lock, so a cost ask
    # and (say) a destructive-file ask can prompt concurrently.
    assert _native_ask_gate_lock("8e32600337d08f59ad381caf96a90659", "other_policy") is not lock_a
    # Different session → different lock, so sessions stay independent.
    assert (
        _native_ask_gate_lock("19b2d8e5c4e1733f25034907cb7d05ed", "session_cost_guard")
        is not lock_a
    )


async def test_concurrent_cost_asks_serialize_and_collapse_sibling(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Parallel native tool calls that trip one cost checkpoint prompt once.

    Reproduces the reported bug: a claude/codex-native agent fires several
    tool calls at once; each spawns a ``PreToolUse`` hook that lands here
    concurrently, and every one independently crosses the same cost
    warning threshold. Without the per-(session, policy) lock, each would
    publish its own approval gate and the human would be asked N times for
    one decision.

    The gate is stubbed to stand in for the human-approval wait (the real
    gate's elicitation parking is covered by the accept/decline tests
    above). The stub holds the *first* entrant — and therefore the real
    lock the route handler acquires around it — until the test releases
    it, then records the ASKing policy's checkpoint exactly as the real
    gate does on accept. The assertions prove (1) a second concurrent ask
    can NOT enter the gate while the first is pending (the lock serializes
    them) and (2) once the first records approval, the sibling
    re-evaluates to ALLOW and never prompts. Delete the
    ``async with _native_ask_gate_lock(...)`` wrapper (or the re-evaluate
    inside it) and this test fails: ``entries`` reaches 2 and the second
    request would prompt again.
    """
    agent = await create_test_agent(
        client,
        guardrails={
            "policies": {
                "session_cost_guard": {
                    "type": "function",
                    "function": {
                        "path": "omnigent.policies.builtins.cost.cost_budget",
                        "arguments": {
                            # Hard cap far above the seeded cost so only the
                            # soft warning (ASK) fires, never a DENY.
                            "max_cost_usd": 1000.0,
                            "ask_thresholds_usd": [0.10],
                        },
                    },
                }
            }
        },
    )
    session_id = await _create_session(client, agent["id"])

    # Seed cumulative cost just past the $0.10 warning checkpoint (the
    # engine reads total_cost_usd from the conversation's session_usage).
    store = SqlAlchemyConversationStore(db_uri)
    store.set_session_usage(session_id, {"total_cost_usd": 0.13})

    entries = 0
    first_in_gate = asyncio.Event()
    second_in_gate = asyncio.Event()
    release_first = asyncio.Event()

    async def _controllable_gate(
        request: Any,
        *,
        session_id: str,
        phase: Any,
        data: dict[str, Any],
        engine: Any,
        result: Any,
        conversation_store: Any,
        elicitation_id: str | None = None,
        content_preview: str | None = None,
        effects: Any = None,
    ) -> bool:
        """
        Stand-in for ``_hold_native_ask_gate`` that simulates accept.

        The first entrant blocks (holding the route handler's lock) until
        the test releases it; a second entrant trips ``second_in_gate`` so
        the test can detect a serialization failure. Every entrant then
        records the ASKing policy's ``state_updates`` exactly as the real
        gate does on accept (POLICIES.md §7.2) and returns ``True``.

        :param request: FastAPI request (unused by the stub).
        :param session_id: Session id (unused by the stub).
        :param phase: Enforcement phase (unused by the stub).
        :param data: Proto event data (unused by the stub).
        :param engine: The policy engine — used to persist the approved
            checkpoint so a sibling's rebuild observes it.
        :param result: The composed ASK result carrying ``state_updates``.
        :param conversation_store: Conversation store (unused by the stub).
        :returns: ``True`` (accept) for every entrant.
        """
        nonlocal entries
        entries += 1
        if entries == 1:
            first_in_gate.set()
            await release_first.wait()
        elif entries == 2:
            second_in_gate.set()
        if result.state_updates:
            engine.apply_state_updates(result.state_updates, approved=True)
        return True

    monkeypatch.setattr(sessions_routes, "_hold_native_ask_gate", _controllable_gate)

    first = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )
    # First request reaches the gate and is now holding the lock.
    await asyncio.wait_for(first_in_gate.wait(), timeout=5.0)

    second = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_tool_call_request("Bash"),
        )
    )
    # The second request crosses the same checkpoint, so without the lock
    # it would enter the gate immediately. With the lock it blocks on lock
    # acquisition and cannot reach the gate while the first holds it. A
    # generous bounded wait: in the broken (no-lock) world the second entry
    # fires in milliseconds; in the correct world it can never fire here.
    second_entered = False
    try:
        await asyncio.wait_for(second_in_gate.wait(), timeout=1.0)
        second_entered = True
    except TimeoutError:
        second_entered = False
    assert not second_entered, (
        "A second concurrent cost ask entered the gate while the first was "
        "still pending. The per-(session, policy) lock failed to serialize "
        "them, so the human would be prompted twice for one $0.10 checkpoint."
    )

    # Release the first ask: it records the checkpoint and returns ALLOW.
    release_first.set()
    first_resp = await asyncio.wait_for(first, timeout=5.0)
    second_resp = await asyncio.wait_for(second, timeout=5.0)

    # 1 = the single prompt the human should ever see. If 2, the sibling
    # re-evaluated to ASK instead of ALLOW (the recorded checkpoint was not
    # observed) or the lock did not serialize the two requests.
    assert entries == 1, (
        f"Expected exactly one ASK gate entry for two concurrent tool calls "
        f"crossing the same checkpoint, got {entries}."
    )
    # First ask was accepted → ALLOW.
    assert first_resp.json()["result"] == "POLICY_ACTION_ALLOW", first_resp.text
    # Sibling re-evaluated under the lock against the recorded checkpoint →
    # ALLOW with no second prompt.
    assert second_resp.json()["result"] == "POLICY_ACTION_ALLOW", second_resp.text


# ── LLM_REQUEST / LLM_RESPONSE phase tests ───────────────────


async def test_llm_request_allow_when_no_matching_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    PHASE_LLM_REQUEST with no policies returns ALLOW (unspecified
    pass-through).

    Verifies the proto mapping ``PHASE_LLM_REQUEST`` →
    ``Phase.LLM_REQUEST`` is correct. If the mapping still pointed
    at ``Phase.REQUEST``, the policy engine would route to the wrong
    phase and possibly match session-level REQUEST policies instead.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_request_payload(messages_count=10),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # No policies registered → ALLOW (unspecified pass-through).
    assert body["result"] in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"), (
        f"Expected ALLOW or UNSPECIFIED for no-policy session, got {body['result']}. "
        "If DENY, a default policy may be incorrectly matching LLM_REQUEST."
    )


async def test_llm_request_deny_by_function_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A function policy targeting ``llm_request`` correctly denies
    large prompt payloads.

    The policy checks ``messages_count > 100`` in the data dict.
    This verifies that ``_build_evaluation_context`` passes the
    full data dict as ``content`` for LLM_REQUEST (not just text).
    """
    _patch_default_policies(monkeypatch, f"{__name__}._deny_large_llm_request")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Small request → ALLOW
    resp_allow = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_request_payload(messages_count=50),
    )
    assert resp_allow.status_code == 200, resp_allow.text
    assert resp_allow.json()["result"] == "POLICY_ACTION_ALLOW", (
        "50 messages should be allowed by the policy (threshold is 100). "
        "If DENY, the policy condition is wrong or the data wasn't passed correctly."
    )

    # Large request → DENY
    resp_deny = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_request_payload(messages_count=200),
    )
    assert resp_deny.status_code == 200, resp_deny.text
    deny_body = resp_deny.json()
    assert deny_body["result"] == "POLICY_ACTION_DENY", (
        "200 messages should be denied by the policy (threshold is 100). "
        "If ALLOW, the messages_count data wasn't passed through to the policy callable."
    )
    assert "200 messages" in deny_body.get("reason", ""), (
        "Reason should mention the message count to confirm data propagation."
    )


async def test_llm_response_deny_by_function_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A function policy targeting ``llm_response`` correctly denies
    responses containing PII markers.

    The policy checks for ``SSN`` in ``text_preview``. This
    verifies the ``_build_evaluation_context`` passes the data dict
    as ``content`` for ``LLM_RESPONSE``.
    """
    _patch_default_policies(monkeypatch, f"{__name__}._deny_llm_response_with_pii")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    # Clean response → ALLOW
    resp_allow = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_response_payload(text_preview="Hello, how can I help?"),
    )
    assert resp_allow.status_code == 200, resp_allow.text
    assert resp_allow.json()["result"] == "POLICY_ACTION_ALLOW", (
        "Clean response should be allowed. "
        "If DENY, the policy fired incorrectly on non-PII content."
    )

    # PII response → DENY
    resp_deny = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_response_payload(text_preview="Your SSN is 123-45-6789"),
    )
    assert resp_deny.status_code == 200, resp_deny.text
    deny_body = resp_deny.json()
    assert deny_body["result"] == "POLICY_ACTION_DENY", (
        "Response containing SSN should be denied. "
        "If ALLOW, the text_preview wasn't passed to the policy callable."
    )
    assert "PII" in deny_body.get("reason", ""), (
        "Reason should mention PII to confirm the correct policy fired."
    )


@pytest.mark.parametrize("replay_summary", [False, True])
async def test_llm_response_deny_marks_the_relayed_turn_unless_a_side_call(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    replay_summary: bool,
) -> None:
    """A denied restored-history summary must not replace the turn's own reply."""
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.common import (
        _llm_response_denied_turns,
        _runner_relay_tasks,
    )

    _patch_default_policies(monkeypatch, f"{__name__}._deny_llm_response_with_pii")
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    payload = _llm_response_payload(text_preview="Your SSN is 123-45-6789")
    if replay_summary:
        payload["event"]["data"]["replay_summary"] = True
    relay_task = asyncio.get_running_loop().create_future()
    monkeypatch.setitem(_runner_relay_tasks, session_id, SimpleNamespace(task=relay_task))
    try:
        resp = await client.post(f"/v1/sessions/{session_id}/policies/evaluate", json=payload)
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"] == "POLICY_ACTION_DENY"
        assert (session_id in _llm_response_denied_turns) is not replay_summary
    finally:
        _llm_response_denied_turns.pop(session_id, None)
        relay_task.cancel()


async def test_llm_response_allow_when_no_matching_policy(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    PHASE_LLM_RESPONSE with no policies returns ALLOW.

    Symmetric with the LLM_REQUEST no-policy test.
    """
    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=_llm_response_payload(),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"), (
        f"Expected ALLOW or UNSPECIFIED for no-policy session, got {body['result']}."
    )


# The wire phases the evaluate route accepts, and whether ``event.data`` may
# be a bare string on that phase. Both the guard and this table are derived
# from the same rule, so a phase cannot be validated in production and left
# out of the oracle — which is how null and empty-string survived a round.
_EVALUATE_PHASES: tuple[tuple[str, bool], ...] = (
    ("PHASE_TOOL_CALL", False),
    ("PHASE_TOOL_RESULT", False),
    ("PHASE_LLM_REQUEST", False),
    ("PHASE_LLM_RESPONSE", False),
    ("PHASE_REQUEST", True),
)

# Everything that is not an object, including the two that normalize to an
# empty object rather than erroring. A non-empty list is included alongside
# the empty one deliberately: both are non-dict and must be rejected the
# same way, but a mutation that special-cased "falsy" values (None, False,
# 0, "", []) while accepting any truthy non-dict would have passed with only
# the empty list present — [] is falsy, [1] is not.
_NON_OBJECT_DATA: tuple[tuple[object, str], ...] = (
    (None, "null"),
    (False, "false"),
    (0, "zero"),
    ("", "empty-string"),
    ("a string", "raw-string"),
    ([], "empty-list"),
    ([1], "non-empty-list"),
    (7, "int"),
)


def _valid_name_fields(phase: str) -> dict[str, object]:
    """Fields that satisfy the tool-name rule for *phase*, if it has one."""
    if phase == "PHASE_TOOL_RESULT":
        return {"request_data": {"name": "Bash"}}
    return {}


def _malformed_evaluate_events() -> list[tuple[dict[str, object], str]]:
    """Build the malformed-payload table from the rules being enforced.

    Generated rather than hand-listed so neither rule can be covered for one
    phase and missed for another — the defect this guard was written for, and
    then repeated twice: once by validating raw ``data`` only on phases that
    keep their tool name there, and once by accepting every falsy value that
    normalizes to an empty object.
    """
    cases: list[tuple[dict[str, object], str]] = [
        ({"type": ["not", "hashable"]}, "unhashable event.type"),
    ]
    for phase, allows_string in _EVALUATE_PHASES:
        for bad, why in _NON_OBJECT_DATA:
            if allows_string and isinstance(bad, str):
                continue  # a legitimate wire form on this phase
            event: dict[str, object] = {"type": phase, **_valid_name_fields(phase)}
            if bad is not None:
                event["data"] = bad
            cases.append((event, f"{why} data on {phase}"))
    cases += [
        ({"type": "PHASE_TOOL_CALL", "data": {}}, "no name key in TOOL_CALL data"),
        ({"type": "PHASE_TOOL_CALL", "data": {"name": ""}}, "empty TOOL_CALL name"),
        ({"type": "PHASE_TOOL_CALL", "data": {"name": 7}}, "non-string TOOL_CALL name"),
        ({"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}}, "no name source at all"),
        (
            {"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}, "request_data": {"name": ""}},
            "empty request_data.name and no target",
        ),
        (
            {"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}, "target": ""},
            "empty target and no request_data",
        ),
        (
            {"type": "PHASE_TOOL_RESULT", "data": {"result": "ok"}, "request_data": "a string"},
            "non-object request_data with no target",
        ),
        (
            {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash"}, "context": 7},
            "non-object context",
        ),
    ]
    return cases


@pytest.mark.asyncio
async def test_policy_evaluate_rejects_malformed_event_shapes(
    client: httpx.AsyncClient,
) -> None:
    """
    Malformed hook payloads must be rejected with a structured 400.

    Every falsy ``data`` here used to normalize to ``{}`` before validation
    and return 200/ALLOW — on a tool phase that means tool-name-scoped
    policies were skipped entirely on a BLOCKING hook, which is worse than
    the 500s the earliest guards were added for. The phase strings are the
    wire values (``PHASE_*``); using the internal names short-circuits at the
    unknown-type check and never reaches these guards, so the suite once
    stayed green with the validation deleted.

    One session for the whole table: each case is an independent request, so a
    fresh session per case bought nothing but setup time. Every acceptance is
    collected before asserting, so one run reports every case that regressed,
    and the structured error code is checked rather than the status alone.
    """
    from tests.server.helpers import create_test_session

    snap = await create_test_session(client, title="malformed-events")
    accepted: list[str] = []
    for event, why in _malformed_evaluate_events():
        resp = await client.post(
            f"/v1/sessions/{snap['id']}/policies/evaluate",
            json={"event": event},
        )
        if resp.status_code != 400:
            accepted.append(f"{why}: {resp.status_code} {resp.text[:120]}")
            continue
        body = resp.json()
        code = (body.get("error") or {}).get("code") if isinstance(body, dict) else None
        if code != "invalid_input":
            accepted.append(f"{why}: 400 but code={code!r}")
    assert not accepted, "malformed payloads accepted:\n" + "\n".join(accepted)


@pytest.mark.asyncio
async def test_policy_evaluate_gates_every_first_party_tool_result_shape(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Both established spellings of the tool name are accepted AND gated.

    Requiring ``request_data.name`` rejected the OpenCode plugin's shape,
    which sends the tool in ``event.target`` — and that producer converts any
    non-2xx into ALLOW, so a stricter guard silently disabled its policies
    instead of tightening them.

    Asserting a 200 would not be enough: the guard could accept the shape
    while the engine still saw no tool name, leaving tool-scoped policies
    skipped exactly as before. A tool-scoped DENY is asserted instead, so the
    resolved name has to reach the container the engine reads.
    """
    deny_policy = FunctionPolicySpec(
        name="admin__deny_bash_result",
        on=None,
        function=FunctionRef(path=f"{__name__}._deny_bash_tool_result"),
    )
    original_caps = get_caps()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: RuntimeCaps(
            execution_timeout=original_caps.execution_timeout,
            default_policies=[deny_policy],
        ),
    )

    agent = await create_test_agent(client)
    session_id = await _create_session(client, agent["id"])
    shapes = {
        "request_data.name (claude-native, tool dispatch)": {
            "type": "PHASE_TOOL_RESULT",
            "data": {"result": "ok"},
            "request_data": {"name": "Bash"},
        },
        "target (opencode plugin)": {
            "type": "PHASE_TOOL_RESULT",
            "data": {"result": "ok"},
            "target": "Bash",
        },
    }
    for why, event in shapes.items():
        resp = await client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json={"event": event},
        )
        assert resp.status_code == 200, f"{why}: {resp.status_code} {resp.text[:160]}"
        assert resp.json()["result"] == "POLICY_ACTION_DENY", (
            f"{why}: the tool-scoped policy did not see a tool name — {resp.text[:160]}"
        )


_EVALUATE_USER = "alice@example.com"


@pytest.fixture()
def auth_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """App with permissions + header auth, for route-level SQL budgeting."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )


@pytest_asyncio.fixture()
async def auth_client(auth_app: FastAPI, mock_llm: Any, tmp_path: Path):
    """Async client against the auth-enabled app."""
    from omnigent.runtime import set_harness_process_manager
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    pm = HarnessProcessManager(tmp_parent=tmp_path / "harness_pm")
    await pm.start()
    set_harness_process_manager(pm)
    transport = httpx.ASGITransport(app=auth_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    mock_llm.release_all()
    set_harness_process_manager(None)
    await pm.shutdown()


async def _seed_authenticated_session(auth_client: httpx.AsyncClient, db_uri: str) -> str:
    """Create a real agent-bound session and grant it to the test user.

    Uses the real create path (a genuine uploaded bundle) so the agent
    cache can load the spec — a fabricated agent row with a fake bundle
    location cannot be loaded and the route would bail before the work
    this budget measures.
    """
    import json as _json

    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from tests.server.helpers import build_agent_bundle

    perms = SqlAlchemyPermissionStore(db_uri)
    perms.ensure_user(_EVALUATE_USER)
    headers = {"X-Forwarded-Email": _EVALUATE_USER}
    resp = await auth_client.post(
        "/v1/sessions",
        data={"metadata": _json.dumps({"title": "budget"})},
        files={
            "bundle": (
                "agent.tar.gz",
                # The agent MUST declare a policy: with no policies the route
                # short-circuits via ``any_policies_apply`` before building an
                # engine, so a budget measured without one would not cover the
                # preload path at all (it silently didn't, first time round).
                build_agent_bundle(
                    name="budget-agent",
                    guardrails={
                        "policies": {
                            "allow_all": {
                                "type": "function",
                                "on": ["tool_call"],
                                "function": "omnigent.policies.builtins.safety.ask_on_os_tools",
                            }
                        }
                    },
                ),
                "application/gzip",
            )
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["session_id"]
    perms.grant(_EVALUATE_USER, session_id, LEVEL_OWNER)
    return session_id


# Measured SQL-statement budget for the AUTHENTICATED evaluate route — the
# blocking PreToolUse hook. Counted as executed statements, not store-method
# calls: a store-call oracle cannot see that one call fans out to three
# statements (conversation + metadata + labels), which is exactly how an
# earlier "6 queries" claim survived being wrong by five.
#
# Measured (both dialects) for the seed below: one owner grant, one agent
# declaring one tool_call policy, one conversation, no declared labels, no
# children. Composition: the handler's conversation load 3, session-policy
# lookup, agent row, spawn-tree read 4: the walk of the tree's ids and usage,
# then full rows for the session and its root as one bulk triplet, at any tree
# size within a page. (It was a 3-statement listing that hydrated every member.)
#
# ACL resolution used to add 3 more (users + the user and public grants). The
# warm-up request below now also warms the permission store's resolve_access
# cache, so the steady-state route serves the access decision from memory —
# which is the production hot path, since the check re-runs on every event of a
# turn. A cold process still pays those 3.
#
# This is the number the PR must quote — an earlier description claimed 6.
# It is also the oracle for the preload optimisation: dropping the
# ``conversation=`` argument makes the builder re-read the conversation and
# pushes this up, which no behavioural assertion can see because both
# variants return the same verdict.
_EVALUATE_ROUTE_SQL_BUDGET = 9


@pytest.mark.asyncio
async def test_authenticated_evaluate_route_sql_budget(
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Pin the route's SQL count so the description cannot drift from the code,
    and so removing the preload is detectable.

    This is the oracle for the preload optimisation: dropping the
    ``conversation=`` argument in ``_build_engine`` makes the builder read
    the conversation again, which changes this count. A behavioural
    assertion alone cannot see that, because both variants return the same
    verdict.
    """
    from sqlalchemy import event as sa_event

    from omnigent.db.utils import _engine_cache

    session_id = await _seed_authenticated_session(auth_client, db_uri)
    headers = {"X-Forwarded-Email": _EVALUATE_USER}
    payload = {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "data": {"name": "echo", "arguments": {}},
        }
    }
    # Warm the spec / policy / ACL caches so the count is the steady-state one.
    await auth_client.post(
        f"/v1/sessions/{session_id}/policies/evaluate", json=payload, headers=headers
    )

    engine = _engine_cache[db_uri]
    statements: list[str] = []

    def _on_exec(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith("PRAGMA"):
            statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _on_exec)
    try:
        resp = await auth_client.post(
            f"/v1/sessions/{session_id}/policies/evaluate", json=payload, headers=headers
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", _on_exec)

    assert resp.status_code == 200, resp.text
    assert len(statements) == _EVALUATE_ROUTE_SQL_BUDGET, [
        s.split("\n")[0][:80] for s in statements
    ]
