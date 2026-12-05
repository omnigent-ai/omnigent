"""
Integration tests for ``POST /v1/sessions/{id}/elicitations/{eid}/resolve``.

This is the dedicated URL endpoint for URL-based elicitation: an
elicitation published in ``mode == "url"`` carries this path as its
``params.url``, and the client hits it directly with the MCP
:class:`ElicitationResult` body instead of POSTing a generic
``approval`` session event. Both paths converge on the shared
``_resolve_elicitation`` helper, so these tests assert the URL
endpoint drives the *same* resolution pipeline:

- Allow / decline round-trips: park a real server-side harness
  Future via the Claude ``PermissionRequest`` hook, resolve it
  through the URL endpoint, and assert the hook returns the matching
  ``decision.behavior``. This proves the URL endpoint resolves the
  ``_harness_elicitation_registry`` Future identically to the event
  path.
- 404 on unknown session and 422 on a malformed verdict — boundary
  validation.
- cross-session guard: a verdict delivered under a
  *different* session must not resolve another session's Future.
- Route-level cross-user guard: a non-owner cannot reach the
  endpoint when auth is active.

Uses the shared ``client`` fixture (real stores + mock LLM) for the
single-user pipeline tests and the auth-enabled ``auth_client`` from
``test_sessions_permissions`` for the cross-user gate.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from typing import Any
from urllib import request as urllib_request
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI

from omnigent.cli_auth import databricks_request_headers
from omnigent.native import native_cost_popup
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from omnigent.runtime import get_caps, pending_elicitations, session_stream
from omnigent.runtime.caps import RuntimeCaps
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.spec.types import FunctionPolicySpec, FunctionRef
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests.server.helpers import create_test_agent
from tests.server.helpers import policy_tool_call_request as _tool_call_request
from tests.server.integration.test_sessions_attribution import _bind_runner

pytestmark = pytest.mark.asyncio


# ── Policy callable used by public /policies/evaluate coverage ─────


def _ask_for_bash(event: dict[str, Any]) -> dict[str, Any]:
    """
    Policy that requires human approval for Bash tool calls.

    :param event: V0 policy event dict.
    :returns: ASK for Bash tool calls, ALLOW otherwise.
    """
    if event.get("type") != "tool_call":
        return {"result": "ALLOW"}
    data = event.get("data")
    tool = data.get("name", "") if isinstance(data, dict) else ""
    if tool == "Bash":
        return {"result": "ASK", "reason": "Approve child tool call"}
    return {"result": "ALLOW"}


async def _create_session(
    client: httpx.AsyncClient,
    agent_id: str,
    *,
    user: str | None = None,
) -> str:
    """
    Create a minimal session and return its id.

    :param client: Test HTTP client.
    :param agent_id: Agent to bind.
    :param user: Optional ``X-Forwarded-Email`` identity for
        auth-enabled apps, e.g. ``"alice@example.com"``. ``None``
        sends no header (single-user / no-auth setups).
    :returns: New session id.
    """
    headers = {"X-Forwarded-Email": user} if user is not None else None
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent_id},
        headers=headers,
    )
    assert resp.status_code == 201, f"create failed: {resp.status_code} {resp.text}"
    return resp.json()["id"]


def _create_child_session(
    db_uri: str,
    *,
    parent_id: str,
    agent_id: str,
    title: str = "codex-child:approval",
) -> str:
    """
    Create a child conversation under a parent session.

    :param db_uri: Test database URI.
    :param parent_id: Parent session id, e.g. ``"ead6d59a6b650d19dbdf61ec32426f4e"``.
    :param agent_id: Agent id inherited by the child.
    :param title: Sub-agent title in ``"<agent>:<name>"`` form, e.g.
        ``"codex-child:approval"``. Must be unique per parent — the DB
        enforces ``(parent_conversation_id, title)`` uniqueness, so a
        fan-out test creating multiple children under one parent must
        pass distinct titles.
    :returns: Child session id, e.g. ``"ff5cac23d0beb79fad914046049f32ff"``.
    """
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(
        kind="sub_agent",
        title=title,
        parent_conversation_id=parent_id,
        agent_id=agent_id,
    )
    return child.id


def _patch_default_policies(monkeypatch: pytest.MonkeyPatch, fn_path: str) -> None:
    """
    Install one function policy as the runtime default policy.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param fn_path: Dotted path to the policy callable, e.g.
        ``"tests.server.integration.test_sessions_elicitation_resolve_url._ask_for_bash"``.
    :returns: None.
    """
    original_caps = get_caps()
    patched_caps = RuntimeCaps(
        execution_timeout=original_caps.execution_timeout,
        default_policies=[
            FunctionPolicySpec(
                name="admin__ask_bash",
                on=None,
                function=FunctionRef(path=fn_path),
            )
        ],
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_caps",
        lambda: patched_caps,
    )


async def _drain_until_elicitation(
    session_id: str,
    *,
    subscribed: asyncio.Event | None = None,
    timeout_s: float = 5.0,
) -> str:
    """
    Block on the session SSE stream until a
    ``response.elicitation_request`` event arrives; return its id.

    The permission hook publishes the SSE event before parking on
    the Future, so subscribing is the simplest way to learn the
    generated id without monkey-patching ``secrets``.

    :param session_id: Session to subscribe to.
    :param subscribed: Optional event to set once the stream
        subscriber is registered.
    :param timeout_s: Max seconds to wait before failing the test.
    :returns: The published ``elicitation_id``.
    """
    event = await _drain_until_elicitation_event(
        session_id,
        subscribed=subscribed,
        timeout_s=timeout_s,
    )
    elicitation_id = event.get("elicitation_id")
    assert isinstance(elicitation_id, str) and elicitation_id, (
        f"elicitation event missing id: {event!r}"
    )
    return elicitation_id


async def _drain_until_elicitation_event(
    session_id: str,
    *,
    subscribed: asyncio.Event | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """
    Block on a session stream until an elicitation event arrives.

    :param session_id: Session to subscribe to.
    :param subscribed: Optional event to set once the stream
        subscriber is registered, e.g. before publishing a prompt
        that would otherwise be dropped by the live-tail stream.
    :param timeout_s: Max seconds to wait before failing the test.
    :returns: The full ``response.elicitation_request`` event.
    """

    async def _on_subscribed() -> tuple[dict[str, Any], ...]:
        """
        Signal that the live-tail subscriber has been registered.

        :returns: Empty snapshot event tuple.
        """
        if subscribed is not None:
            subscribed.set()
        return ()

    async with asyncio.timeout(timeout_s):
        async for event in session_stream.subscribe(
            session_id,
            on_subscribed=_on_subscribed,
        ):
            if event.get("type") == "response.elicitation_request":
                return event
    raise AssertionError("subscribe loop ended without an elicitation event")


async def _drain_until_elicitation_resolved(
    session_id: str,
    elicitation_id: str,
    *,
    subscribed: asyncio.Event | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """
    Block on a session stream until one elicitation resolves.

    :param session_id: Session to subscribe to.
    :param elicitation_id: Elicitation id to wait for, e.g.
        ``"elicit_abc123"``.
    :param subscribed: Optional event to set once the stream
        subscriber is registered.
    :param timeout_s: Max seconds to wait before failing the test.
    :returns: The full ``response.elicitation_resolved`` event.
    """

    async def _on_subscribed() -> tuple[dict[str, Any], ...]:
        """
        Signal that the live-tail subscriber has been registered.

        :returns: Empty snapshot event tuple.
        """
        if subscribed is not None:
            subscribed.set()
        return ()

    async with asyncio.timeout(timeout_s):
        async for event in session_stream.subscribe(
            session_id,
            on_subscribed=_on_subscribed,
        ):
            if (
                event.get("type") == "response.elicitation_resolved"
                and event.get("elicitation_id") == elicitation_id
            ):
                return event
    raise AssertionError(f"subscribe loop ended without resolved event for {elicitation_id}")


def _claude_permission_payload(tool_name: str = "Bash") -> dict[str, Any]:
    """
    Build a realistic Claude ``PermissionRequest`` hook body.

    :param tool_name: Tool Claude wants to call, e.g. ``"Bash"``.
    :returns: JSON-serializable payload mirroring Claude Code's
        published wire shape for the ``PermissionRequest`` event.
        Deliberately carries no ``tool_use_id``: the real
        PermissionRequest payload has no per-call id (it is minted only
        when the tool call is emitted, after this permission check).
    """
    return {
        "session_id": "claude_sess_abc",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": tool_name,
        "tool_input": {"command": "ls -la"},
    }


def _claude_ask_user_question_payload() -> dict[str, Any]:
    """
    Build a realistic Claude ``PermissionRequest`` body for AskUserQuestion.

    Mirrors the wire shape Claude Code sends when its built-in
    ``AskUserQuestion`` tool needs permission: ``tool_input`` carries the
    full ``questions`` list (each with ``options``), which the server
    projects into the structured ``params.ask_user_question`` extra. Used
    to prove a sub-agent's interactive question card mirrors to the parent.

    :returns: JSON-serializable PermissionRequest payload whose
        ``tool_name`` is ``"AskUserQuestion"``.
    """
    return {
        "session_id": "claude_sess_ask",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": "AskUserQuestion",
        "tool_input": {
            "questions": [
                {
                    "question": "Which database should the worker target?",
                    "header": "Database",
                    "multiSelect": False,
                    "options": [
                        {"label": "postgres", "description": "Primary store"},
                        {"label": "sqlite", "description": "Local dev"},
                    ],
                },
            ],
        },
    }


async def _park_permission_hook_on(
    client: httpx.AsyncClient,
    hook_session_id: str,
    watch_session_id: str,
    *,
    payload: dict[str, Any],
) -> tuple[asyncio.Task[httpx.Response], dict[str, Any]]:
    """
    Fire a Claude PermissionRequest on one session, watch another's stream.

    Subscribes to ``watch_session_id`` (the parent), then POSTs the
    PermissionRequest hook to ``hook_session_id`` (the child). Returns the
    in-flight hook task plus the full mirrored elicitation event observed
    on the watched stream — so callers can assert the mirrored
    ``params`` (``target_session_id``, ``ask_user_question``, etc.).

    :param client: Test HTTP client.
    :param hook_session_id: Session the hook fires against (the child).
    :param watch_session_id: Session whose stream is drained for the
        mirrored event (the parent/ancestor).
    :param payload: PermissionRequest body to POST.
    :returns: ``(hook_task, mirrored_event)``.
    """
    subscribed = asyncio.Event()
    drain_task = asyncio.create_task(
        _drain_until_elicitation_event(watch_session_id, subscribed=subscribed)
    )
    await subscribed.wait()
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{hook_session_id}/hooks/permission-request",
            json=payload,
        )
    )
    event = await drain_task
    return hook_task, event


async def _park_permission_hook(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    tool_name: str = "Bash",
) -> tuple[asyncio.Task[httpx.Response], str]:
    """
    Fire the Claude ``PermissionRequest`` hook and capture its
    parked elicitation id.

    Starts the hook POST as a background task (it blocks on the
    server-side Future until a verdict arrives) and subscribes to
    the stream to learn the minted ``elicitation_id``.

    :param client: Test HTTP client.
    :param session_id: Session the hook fires against.
    :param tool_name: Tool name in the hook payload.
    :returns: The in-flight hook-POST task and the parked
        ``elicitation_id``.
    """
    subscribed = asyncio.Event()
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id, subscribed=subscribed))
    await subscribed.wait()
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=_claude_permission_payload(tool_name),
        )
    )
    elicitation_id = await drain_task
    return hook_task, elicitation_id


async def test_resolve_url_allow_round_trip(client: httpx.AsyncClient) -> None:
    """
    A verdict delivered to the URL endpoint resolves a parked
    server-side Future: Claude's permission hook returns
    ``decision.behavior == "allow"``.

    This is the core proof that URL-based resolution is wired to the
    same ``_harness_elicitation_registry`` the ``approval`` event
    path uses. If the endpoint didn't route through
    ``_resolve_elicitation``, the hook would never wake and this
    would time out.
    """
    agent = await create_test_agent(client, "test-resolve-url-allow")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    # The accept verdict must map to Claude's allow behavior — proves
    # the ElicitationResult reached the parked Future intact.
    assert resp.json() == {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "allow"},
        }
    }


async def test_child_codex_elicitation_bubbles_to_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A Codex child approval prompt is actionable from the parent stream.

    The Codex hook parks the Future under the child session id. A user
    sitting in the parent Nessie chat still needs the full approval
    payload, plus the child id to resolve against. This test subscribes
    to the parent stream, fires a real Codex command-approval hook on
    the child, and proves the parent receives a mirrored
    ``response.elicitation_request`` with ``params.target_session_id``.

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-child-codex-bubble")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])

    parent_subscribed = asyncio.Event()
    parent_drain = asyncio.create_task(
        _drain_until_elicitation_event(parent_id, subscribed=parent_subscribed)
    )
    hook_task: asyncio.Task[httpx.Response] | None = None
    parent_resolved: asyncio.Task[dict[str, Any]] | None = None

    try:
        await parent_subscribed.wait()
        hook_task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{child_id}/hooks/codex-elicitation-request",
                json={
                    "id": 7,
                    "method": "item/commandExecution/requestApproval",
                    "params": {
                        "threadId": "thread_child",
                        "turnId": "turn_1",
                        "itemId": "item_cmd",
                        "command": ["date"],
                        "cwd": "/tmp/workspace",
                        "reason": "Verify the clock",
                    },
                },
            )
        )

        event = await parent_drain
        elicitation_id = event.get("elicitation_id")
        assert isinstance(elicitation_id, str) and elicitation_id
        assert event["type"] == "response.elicitation_request"
        assert event["params"]["target_session_id"] == child_id
        assert event["params"]["phase"] == "codex_command_approval"
        assert event["params"]["command"] == "date"

        parent_resolved_subscribed = asyncio.Event()
        parent_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                parent_id,
                elicitation_id,
                subscribed=parent_resolved_subscribed,
            )
        )
        await parent_resolved_subscribed.wait()

        verdict = await client.post(
            f"/v1/sessions/{child_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert verdict.status_code == 202, verdict.text

        resolved_event = await parent_resolved
        assert resolved_event == {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation_id,
            "action": "accept",
        }

        resp = await hook_task
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"decision": "accept"}
    finally:
        for task in [parent_drain, parent_resolved, hook_task]:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        pending_elicitations.reset_for_tests()


async def test_child_policy_elicitation_bubbles_to_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A policy ASK under a child is visible and actionable from parent chat.

    The public ``POST /policies/evaluate`` route parks TOOL_CALL ASK
    results behind an elicitation Future. When that route runs for a
    child session, a parent stream subscriber receives the prompt with
    ``target_session_id`` and can resolve the child's gate.

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.runtime import pending_elicitations

    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client, "test-child-policy-bubble")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])
    parent_subscribed = asyncio.Event()
    parent_drain = asyncio.create_task(
        _drain_until_elicitation_event(parent_id, subscribed=parent_subscribed)
    )
    await parent_subscribed.wait()
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{child_id}/policies/evaluate",
            json=_tool_call_request("Bash", {"command": "date"}),
        )
    )
    parent_resolved: asyncio.Task[dict[str, Any]] | None = None

    try:
        event = await parent_drain
        elicitation_id = event.get("elicitation_id")
        assert isinstance(elicitation_id, str) and elicitation_id
        assert event["elicitation_id"] == elicitation_id
        assert event["params"]["target_session_id"] == child_id
        assert event["params"]["message"] == "admin__ask_bash: Approve child tool call"
        assert event["params"]["phase"] == "tool_call"

        parent_resolved_subscribed = asyncio.Event()
        parent_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                parent_id,
                elicitation_id,
                subscribed=parent_resolved_subscribed,
            )
        )
        await parent_resolved_subscribed.wait()

        verdict = await client.post(
            f"/v1/sessions/{child_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert verdict.status_code == 202, verdict.text

        resolved_event = await parent_resolved
        assert resolved_event == {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation_id,
            "action": "accept",
        }

        resp = await evaluate
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"] == "POLICY_ACTION_ALLOW"
    finally:
        if not evaluate.done():
            evaluate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await evaluate
        parent_drain.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await parent_drain
        if parent_resolved is not None and not parent_resolved.done():
            parent_resolved.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await parent_resolved
        pending_elicitations.reset_for_tests()


async def test_decline_verdict_rides_resolved_events_to_parent(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A declined child gate publishes ``action: "decline"`` on the resolve fan-out.

    Regression for the fabricated-approval transcript bug: resolving a
    parked sub-agent approval with ``action == "decline"`` via the
    generic approval event (the exact POST a web card sends) must carry
    the verdict on both the session's and every ancestor's resolved
    event. A bare "resolved" left parent agents narrating an approval
    that did not happen.
    """
    from omnigent.runtime import pending_elicitations

    _patch_default_policies(monkeypatch, f"{__name__}._ask_for_bash")
    agent = await create_test_agent(client, "test-child-decline-verdict")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])
    parent_subscribed = asyncio.Event()
    parent_drain = asyncio.create_task(
        _drain_until_elicitation_event(parent_id, subscribed=parent_subscribed)
    )
    await parent_subscribed.wait()
    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{child_id}/policies/evaluate",
            json=_tool_call_request("Bash", {"command": "date"}),
        )
    )
    child_resolved: asyncio.Task[dict[str, Any]] | None = None
    parent_resolved: asyncio.Task[dict[str, Any]] | None = None

    try:
        event = await parent_drain
        elicitation_id = event.get("elicitation_id")
        assert isinstance(elicitation_id, str) and elicitation_id

        child_subscribed = asyncio.Event()
        child_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                child_id,
                elicitation_id,
                subscribed=child_subscribed,
            )
        )
        await child_subscribed.wait()
        parent_resolved_subscribed = asyncio.Event()
        parent_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                parent_id,
                elicitation_id,
                subscribed=parent_resolved_subscribed,
            )
        )
        await parent_resolved_subscribed.wait()

        # The exact POST shape from the repro: generic approval event,
        # payload nested under ``data``, action decline.
        verdict = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "decline"},
            },
        )
        assert verdict.status_code == 202, verdict.text

        assert await child_resolved == {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation_id,
            "action": "decline",
        }
        assert await parent_resolved == {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation_id,
            "action": "decline",
        }

        resp = await evaluate
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"] == "POLICY_ACTION_DENY"
    finally:
        if not evaluate.done():
            evaluate.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await evaluate
        for task in (child_resolved, parent_resolved):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        pending_elicitations.reset_for_tests()


async def test_child_mcp_elicitation_bubbles_to_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child MCP ``elicitation/create`` prompt is actionable from parent chat.

    When a sub-agent calls a tool whose MCP server sends
    ``elicitation/create``, the runner relays it to AP as a
    ``mcp_elicitation`` event on the child session. The parent
    (Nessie) chat must receive the mirrored prompt with
    ``params.target_session_id`` so the user can answer it there, and
    the resolved signal must mirror back up when the verdict lands —
    otherwise the parent's card never appears (or never clears) for an
    MCP-driven sub-agent prompt. This guards the
    ``_MCP_ELICITATION_TYPE`` branch, which is a separate
    elicitation-origination path from the policy / Codex / Claude
    hooks covered above.

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-child-mcp-bubble")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])

    parent_subscribed = asyncio.Event()
    parent_drain = asyncio.create_task(
        _drain_until_elicitation_event(parent_id, subscribed=parent_subscribed)
    )
    parent_resolved: asyncio.Task[dict[str, Any]] | None = None
    try:
        await parent_subscribed.wait()
        # The runner posts the MCP elicitation as a control event on
        # the child; it resolves synchronously and returns the minted id.
        publish = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "mcp_elicitation",
                "data": {
                    "message": "MCP server asks: proceed with deletion?",
                    "requestedSchema": {
                        "type": "object",
                        "properties": {"confirm": {"type": "boolean"}},
                    },
                },
            },
        )
        # The events route acknowledges control events with 202.
        assert publish.status_code == 202, publish.text
        elicitation_id = publish.json()["elicitation_id"]
        assert isinstance(elicitation_id, str) and elicitation_id

        event = await parent_drain
        assert event["type"] == "response.elicitation_request"
        assert event["elicitation_id"] == elicitation_id
        # The mirrored card carries the child id so the parent UI posts
        # the verdict to the child's resolve endpoint, not the parent's.
        assert event["params"]["target_session_id"] == child_id
        assert event["params"]["message"] == "MCP server asks: proceed with deletion?"

        parent_resolved_subscribed = asyncio.Event()
        parent_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                parent_id,
                elicitation_id,
                subscribed=parent_resolved_subscribed,
            )
        )
        await parent_resolved_subscribed.wait()

        # Resolve via the child session (what the parent UI does with the
        # mirrored target_session_id). The MCP path resolves through the
        # generic approval event → _resolve_elicitation, which mirrors the
        # resolved signal back up to ancestors.
        verdict = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "accept"},
            },
        )
        assert verdict.status_code == 202, verdict.text

        resolved_event = await parent_resolved
        assert resolved_event == {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation_id,
            "action": "accept",
        }
    finally:
        for task in [parent_drain, parent_resolved]:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        pending_elicitations.reset_for_tests()


async def test_child_claude_ask_user_question_bubbles_to_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child claude-native ``AskUserQuestion`` is answerable from parent chat.

    This is the exact path that was observed broken in manual testing: a
    Claude Code sub-agent calls ``AskUserQuestion``; the PermissionRequest
    hook fires on the CHILD session. The parent (Nessie) chat must receive
    the mirrored prompt carrying both ``target_session_id`` AND the
    structured ``ask_user_question`` payload (questions + options) so the
    parent UI renders the interactive picker — not just a text notice.
    Resolving via the CHILD with the user's selections must release the
    worker and feed the selections back to Claude via ``decision.updatedInput``.

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-child-ask-user-question")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])

    hook_task: asyncio.Task[httpx.Response] | None = None
    parent_resolved: asyncio.Task[dict[str, Any]] | None = None
    try:
        hook_task, event = await _park_permission_hook_on(
            client,
            child_id,
            parent_id,
            payload=_claude_ask_user_question_payload(),
        )
        # The mirrored card must carry the child id (so the verdict posts to
        # the child's resolve URL) AND the structured questions (so the
        # parent UI renders the interactive picker, not a bare text notice).
        params = event["params"]
        assert params["target_session_id"] == child_id
        assert params["tool_name"] == "AskUserQuestion"
        aqu = params["ask_user_question"]
        assert aqu["questions"][0]["question"] == "Which database should the worker target?"
        assert aqu["questions"][0]["options"][0]["label"] == "postgres"
        elicitation_id = event["elicitation_id"]

        parent_resolved_subscribed = asyncio.Event()
        parent_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                parent_id, elicitation_id, subscribed=parent_resolved_subscribed
            )
        )
        await parent_resolved_subscribed.wait()

        # Resolve via the CHILD with the user's selection (what the parent UI
        # does: posts the answer to the child's resolve URL).
        verdict = await client.post(
            f"/v1/sessions/{child_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept", "content": {"Database": "postgres"}},
        )
        assert verdict.status_code == 202, verdict.text

        resolved_event = await parent_resolved
        assert resolved_event == {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation_id,
            "action": "accept",
        }

        resp = await hook_task
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # accept → Claude "allow"; selections feed back via updatedInput.answers
        # so Claude skips its own TUI picker and returns the chosen answer.
        decision = body["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "allow"
        assert decision["updatedInput"]["answers"] == {"Database": "postgres"}
    finally:
        for task in [hook_task, parent_resolved]:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        pending_elicitations.reset_for_tests()


async def test_child_claude_permission_bubbles_to_parent_and_declines(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A child claude-native Bash permission mirrors to parent; decline denies.

    Complements the AskUserQuestion case with the plain tool-permission
    flow and the negative verdict: a sub-agent's ``Bash`` permission prompt
    surfaces on the parent with ``target_session_id``; declining via the
    child maps to Claude's ``deny`` behavior (the tool must not run).

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-child-claude-decline")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])

    hook_task: asyncio.Task[httpx.Response] | None = None
    try:
        hook_task, event = await _park_permission_hook_on(
            client,
            child_id,
            parent_id,
            payload=_claude_permission_payload("Bash"),
        )
        assert event["params"]["target_session_id"] == child_id
        assert event["params"]["tool_name"] == "Bash"
        elicitation_id = event["elicitation_id"]

        verdict = await client.post(
            f"/v1/sessions/{child_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "decline"},
        )
        assert verdict.status_code == 202, verdict.text

        resp = await hook_task
        assert resp.status_code == 200, resp.text
        # decline → Claude "deny": the gated Bash command must not run.
        assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    finally:
        if hook_task is not None and not hook_task.done():
            hook_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hook_task
        pending_elicitations.reset_for_tests()


class _InputRequiredRunnerClient:
    """
    Runner-client stub for the MCP proxy MRTR loop.

    The first ``/mcp/execute`` POST returns an ``input_required``
    result (the external MCP server wants user input); the retry
    carrying ``inputResponses`` returns a successful tool output.
    Raises on any third execute — the MRTR loop must make exactly
    two. Posts to other runner paths (e.g. the approval-event
    forward fired by the resolve endpoint) are acknowledged with an
    empty success body and not counted as executes.

    :param mcp_eid: The MCP server's elicitation id key inside
        ``inputRequests``, e.g. ``"mcp_eid_1"``.
    """

    def __init__(self, mcp_eid: str = "mcp_eid_1") -> None:
        self._mcp_eid = mcp_eid
        self.calls: list[dict[str, Any]] = []

    async def post(
        self,
        url: str,
        *,
        json: dict[str, Any],
        timeout: float,
    ) -> httpx.Response:
        """
        Record the execute payload and return the scripted response.

        :param url: Runner path, e.g.
            ``"/v1/sessions/ff5cac23d0beb79fad914046049f32ff/mcp/execute"``.
        :param json: The request body.
        :param timeout: Forward timeout (ignored by the stub).
        :returns: A real ``httpx.Response`` with the scripted JSON.
        """
        if not url.endswith("/mcp/execute"):
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))
        self.calls.append(json)
        if len(self.calls) == 1:
            payload: dict[str, Any] = {
                "result": {
                    "input_required": {
                        "requestState": "mrtr_state_1",
                        "inputRequests": {
                            self._mcp_eid: {
                                "params": {
                                    "mode": "form",
                                    "message": "MCP server asks: overwrite file?",
                                    "requestedSchema": {
                                        "type": "object",
                                        "properties": {"confirm": {"type": "boolean"}},
                                    },
                                },
                            },
                        },
                    },
                },
            }
        elif len(self.calls) == 2:
            payload = {"result": {"output": "tool ran"}}
        else:
            raise AssertionError(
                "runner execute called more than twice — the MRTR loop "
                "should be exactly one input_required round plus one retry"
            )
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


async def test_child_mcp_input_required_bubbles_to_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A child's runner-proxied MCP ``input_required`` prompt is actionable
    from the parent chat.

    The MCP proxy route parks on
    ``_publish_and_wait_for_harness_elicitation`` when the runner
    reports an external MCP server's ``InputRequiredResult``. This is a
    separate origination path from the ``mcp_elicitation`` control
    event covered above — a missed ``conversation_store`` wire here
    means the prompt publishes only on the child and a Nessie parent
    chat never shows the card. Asserts the mirrored request carries
    ``target_session_id``, the resolved signal mirrors back up, and the
    accepted verdict reaches the runner retry as ``inputResponses``.

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-child-mrtr-bubble")
    parent_id = await _create_session(client, agent["id"])
    child_id = _create_child_session(db_uri, parent_id=parent_id, agent_id=agent["id"])

    runner_stub = _InputRequiredRunnerClient()

    async def _fake_get_runner_client(session_id: str, runner_router: Any) -> Any:
        """
        Hand the route the stub in place of a WS-tunnel runner client.

        :param session_id: Session the route wants a runner for.
        :param runner_router: Ignored.
        :returns: The scripted stub client.
        """
        return runner_stub

    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_runner_client",
        _fake_get_runner_client,
    )

    mcp_task: asyncio.Task[httpx.Response] | None = None
    parent_resolved: asyncio.Task[dict[str, Any]] | None = None
    try:
        subscribed = asyncio.Event()
        parent_drain = asyncio.create_task(
            _drain_until_elicitation_event(parent_id, subscribed=subscribed)
        )
        await subscribed.wait()
        mcp_task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{child_id}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "mcp__test__echo", "arguments": {}},
                },
            )
        )
        event = await parent_drain
        # The mirrored card carries the child id so the parent UI posts
        # the verdict to the child's resolve endpoint, not the parent's.
        assert event["params"]["target_session_id"] == child_id
        assert event["params"]["message"] == "MCP server asks: overwrite file?"
        elicitation_id = event["elicitation_id"]

        parent_resolved_subscribed = asyncio.Event()
        parent_resolved = asyncio.create_task(
            _drain_until_elicitation_resolved(
                parent_id,
                elicitation_id,
                subscribed=parent_resolved_subscribed,
            )
        )
        await parent_resolved_subscribed.wait()

        verdict = await client.post(
            f"/v1/sessions/{child_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert verdict.status_code == 202, verdict.text

        # The ancestor card must clear when the child resolves —
        # otherwise the parent chat shows a zombie approval forever.
        resolved_event = await parent_resolved
        assert resolved_event["elicitation_id"] == elicitation_id

        resp = await mcp_task
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # The retry's output survives the round-trip; an error here
        # means the verdict never reached the runner retry.
        assert "error" not in body, f"MCP proxy returned error: {body}"
        assert body["result"]["content"] == [{"type": "text", "text": "tool ran"}]
        # The accept verdict (not a decline default) reached the runner.
        assert runner_stub.calls[1]["params"]["inputResponses"] == {
            "mcp_eid_1": {"action": "accept"},
        }
        assert runner_stub.calls[1]["params"]["requestState"] == "mrtr_state_1"
    finally:
        for task in [mcp_task, parent_resolved]:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        pending_elicitations.reset_for_tests()


async def test_two_children_elicitations_isolated_on_parent_stream(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    Two sub-agents pending at once both surface on the parent, independently.

    A fan-out parent can have multiple children blocked on approvals
    simultaneously. Each child's prompt must mirror to the parent with its
    OWN ``target_session_id``, and resolving one (via its child id) must
    NOT resolve the other — the parent snapshot then shows exactly the
    still-pending one.

    :param client: The test HTTP client.
    :param db_uri: Test database URI.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-two-children-fanout")
    parent_id = await _create_session(client, agent["id"])
    child_a = _create_child_session(
        db_uri, parent_id=parent_id, agent_id=agent["id"], title="worker-a:task"
    )
    child_b = _create_child_session(
        db_uri, parent_id=parent_id, agent_id=agent["id"], title="worker-b:task"
    )

    # Two claude-native Bash prompts, one per child, both mirrored to parent.
    hook_a: asyncio.Task[httpx.Response] | None = None
    hook_b: asyncio.Task[httpx.Response] | None = None
    try:
        hook_a, event_a = await _park_permission_hook_on(
            client, child_a, parent_id, payload=_claude_permission_payload("Bash")
        )
        hook_b, event_b = await _park_permission_hook_on(
            client, child_b, parent_id, payload=_claude_permission_payload("Edit")
        )
        eid_a = event_a["elicitation_id"]
        eid_b = event_b["elicitation_id"]
        assert event_a["params"]["target_session_id"] == child_a
        assert event_b["params"]["target_session_id"] == child_b
        assert eid_a != eid_b

        # The parent snapshot must list BOTH children's prompts, each tagged
        # with its own child id (cold-load replay path).
        snap = await client.get(f"/v1/sessions/{parent_id}")
        assert snap.status_code == 200, snap.text
        by_target = {
            p["params"].get("target_session_id"): p["elicitation_id"]
            for p in snap.json()["pending_elicitations"]
        }
        assert by_target.get(child_a) == eid_a
        assert by_target.get(child_b) == eid_b

        # Resolve ONLY child A. Child B's hook must stay parked.
        verdict_a = await client.post(
            f"/v1/sessions/{child_a}/elicitations/{eid_a}/resolve",
            json={"action": "accept"},
        )
        assert verdict_a.status_code == 202, verdict_a.text
        resp_a = await hook_a
        assert resp_a.status_code == 200, resp_a.text
        assert resp_a.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
        assert not hook_b.done(), "resolving child A wrongly resolved child B's prompt"

        # Now resolve child B independently.
        verdict_b = await client.post(
            f"/v1/sessions/{child_b}/elicitations/{eid_b}/resolve",
            json={"action": "decline"},
        )
        assert verdict_b.status_code == 202, verdict_b.text
        resp_b = await hook_b
        assert resp_b.status_code == 200, resp_b.text
        assert resp_b.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    finally:
        for task in [hook_a, hook_b]:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        pending_elicitations.reset_for_tests()


async def test_resolve_url_decline_round_trip(client: httpx.AsyncClient) -> None:
    """
    A ``decline`` verdict at the URL endpoint maps to Claude's
    ``deny`` behavior.

    Mirrors the allow test; if this regresses, a user's explicit
    refusal at the approve URL would let the tool run anyway.
    """
    agent = await create_test_agent(client, "test-resolve-url-decline")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id, tool_name="Edit")

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "decline"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"


async def test_resolve_url_cancel_round_trip(client: httpx.AsyncClient) -> None:
    """
    A ``cancel`` verdict at the URL endpoint maps to Claude's
    ``deny`` behavior and clears the pending elicitation.

    ``cancel`` is a valid MCP ``ElicitationResult`` action alongside
    ``accept`` and ``decline``. It represents dismissing the prompt
    without an explicit choice, so the gated tool must not run.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-resolve-url-cancel")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id, tool_name="Bash")

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "cancel"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert pending_elicitations.count_for(session_id) == 0


async def test_resolve_url_unknown_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    """
    Resolving against a session that does not exist returns 404.

    The endpoint loads the conversation before resolving so a bad
    URL fails loud rather than silently no-op'ing.
    """
    resp = await client.post(
        "/v1/sessions/1d0b12236c77f69f5073a53583de1a3f/elicitations/elicit_nope/resolve",
        json={"action": "accept"},
    )
    assert resp.status_code == 404, resp.text


async def test_resolve_url_rejects_invalid_action(client: httpx.AsyncClient) -> None:
    """
    A body whose ``action`` is not an MCP literal is rejected at the
    boundary with 422.

    The endpoint types its body as :class:`ElicitationResult`, so
    FastAPI validates the MCP ``action`` enum before any resolution
    runs — a typo can't be silently treated as a non-accept.
    """
    agent = await create_test_agent(client, "test-resolve-url-bad-action")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/elicitations/elicit_anything/resolve",
        json={"action": "approve"},  # not in {"accept","decline","cancel"}
    )
    assert resp.status_code == 422, resp.text


async def test_resolve_url_cross_session_does_not_resolve(
    client: httpx.AsyncClient,
) -> None:
    """
    A verdict delivered under session B must not
    resolve an elicitation owned by session A.

    Parks a Future on session A, then POSTs the verdict to the URL
    endpoint under session B carrying A's elicitation id. The
    ownership check inside ``_resolve_elicitation`` keys off the
    elicitation's recorded owner, so A's hook must stay parked. The
    test then resolves it correctly under A to confirm the Future was
    genuinely still open (not already resolved by the B call).
    """
    agent = await create_test_agent(client, "test-resolve-url-cross-session")
    session_a = await _create_session(client, agent["id"])
    session_b = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_a)

    # Wrong session: B tries to resolve A's elicitation.
    cross = await client.post(
        f"/v1/sessions/{session_b}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    # The endpoint itself accepts the call (B owns the URL path), but
    # the owner-scoped helper must NOT touch A's Future.
    assert cross.status_code == 202, cross.text
    assert not hook_task.done(), "cross-session verdict wrongly resolved another session's Future"

    # Resolve correctly under A so the parked hook returns (and the
    # background task doesn't leak into teardown).
    proper = await client.post(
        f"/v1/sessions/{session_a}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert proper.status_code == 202, proper.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


async def test_resolve_url_cross_user_forbidden(
    auth_client: httpx.AsyncClient,
) -> None:
    """
    A non-owner cannot reach the resolve endpoint when auth is
    active.

    Alice owns the session; Bob's POST to its resolve URL is rejected
    by the ``LEVEL_EDIT`` access gate before any resolution runs. The
    unguessable elicitation id is a capability, but session-owner
    access control is the outer fence — Bob must not get past it even
    with a valid-looking id.
    """
    agent = await create_test_agent(auth_client, user="alice@example.com")
    session_id = await _create_session(auth_client, agent["id"], user="alice@example.com")

    resp = await auth_client.post(
        f"/v1/sessions/{session_id}/elicitations/elicit_whatever/resolve",
        json={"action": "accept"},
        headers={"X-Forwarded-Email": "bob@example.com"},
    )
    # Non-owner is denied (403 forbidden, or 404 to avoid leaking
    # existence — both are acceptable refusals).
    assert resp.status_code in (403, 404), resp.text


# ── Agent refusal, person and cost-popup callers, runner forward ────


def _set_factory(app: FastAPI, enabled: bool) -> None:
    """
    Turn Factory on or off for the app under test.

    :param app: The app whose feature flags each request reads.
    :param enabled: ``True`` to enable Factory, which turns on agent scope.
    """
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if enabled else ""}
    )


_FACTORY_STATES = pytest.mark.parametrize(
    "factory_enabled", [False, True], ids=["factory-off", "factory-on"]
)

_AGENT_TEST_PROJECT_ID = "c" * 32


def _agent_sessions_on_runner(db_uri: str, *session_ids: str) -> dict[str, str]:
    """
    File sessions in one project and bind them to one runner, as agent sessions are.

    With Factory on, agent scope lets a call through only when the agent's session
    is verifiably its runner's and shares the target's project. Setting that up makes
    the refusal under test the one that fires.

    :param db_uri: Test database URI.
    :param session_ids: Sessions an agent may call from, e.g. ``"conv_a"``.
    :returns: The runner-tunnel headers an agent's call from these sessions carries.
    """
    conversations = SqlAlchemyConversationStore(db_uri)
    runner_headers: dict[str, str] = {}
    for session_id in session_ids:
        conversations.set_conversation_project(session_id, _AGENT_TEST_PROJECT_ID)
        runner_headers = _bind_runner(db_uri, session_id)
    return runner_headers


@_FACTORY_STATES
@pytest.mark.parametrize("caller", ["own-session", "other-session", "runner-token"])
async def test_resolve_url_refuses_agent_caller(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    factory_enabled: bool,
    caller: str,
) -> None:
    """
    An agent cannot resolve a parked prompt, its own or another session's.

    A runner marks an agent's call with its source-session header or its tunnel
    token. Both are refused with 403 with Factory on or off, and the prompt stays
    parked until a person answers it.
    """
    _set_factory(app, factory_enabled)
    agent = await create_test_agent(client, "test-resolve-url-agent-refused")
    prompt_session = await _create_session(client, agent["id"])
    other_session = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, prompt_session)
    runner_headers = _agent_sessions_on_runner(db_uri, prompt_session, other_session)
    _record_runner_forwards(monkeypatch)
    agent_headers = {
        "own-session": {**runner_headers, ORCHESTRATION_SOURCE_HEADER: prompt_session},
        "other-session": {**runner_headers, ORCHESTRATION_SOURCE_HEADER: other_session},
        "runner-token": runner_headers,
    }[caller]

    refused = await client.post(
        f"/v1/sessions/{prompt_session}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
        headers=agent_headers,
    )
    assert refused.status_code == 403, refused.text
    assert "Agents cannot answer approval prompts" in refused.text
    assert not hook_task.done(), "an agent's verdict resolved the parked prompt"
    assert pending_elicitations.count_for(prompt_session) == 1

    verdict = await client.post(
        f"/v1/sessions/{prompt_session}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


@_FACTORY_STATES
async def test_resolve_url_allows_person_caller(
    app: FastAPI,
    client: httpx.AsyncClient,
    factory_enabled: bool,
) -> None:
    """
    A person's resolve call, with no runner headers, resolves the prompt.

    Covers the web card, the REPL and the SDK, which all post this way.
    """
    _set_factory(app, factory_enabled)
    agent = await create_test_agent(client, "test-resolve-url-person-allowed")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


@_FACTORY_STATES
async def test_resolve_url_allows_native_cost_popup_verdict(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    factory_enabled: bool,
) -> None:
    """
    The native cost popup's verdict POST is not agent-origin, so it resolves the prompt.

    The popup sends the auth headers the runner writes to its config file, and no
    runner marker. The test captures the request ``_post_verdict`` builds and
    replays it at the server.
    """
    _set_factory(app, factory_enabled)
    agent = await create_test_agent(client, "test-resolve-url-cost-popup")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)
    server_url = "http://omnigent.test"
    sent: list[urllib_request.Request] = []

    def _capture_urlopen(req: urllib_request.Request, timeout: float) -> contextlib.nullcontext:
        sent.append(req)
        return contextlib.nullcontext()

    monkeypatch.setattr(
        native_cost_popup,
        "request",
        SimpleNamespace(Request=urllib_request.Request, urlopen=_capture_urlopen),
    )
    native_cost_popup._post_verdict(
        ap_server_url=server_url,
        auth_headers=databricks_request_headers(server_url, bearer_token="popup-token"),
        session_id=session_id,
        elicitation_id=elicitation_id,
        action="accept",
    )

    (popup_request,) = sent
    sent_names = {name.lower() for name, _ in popup_request.header_items()}
    assert ORCHESTRATION_SOURCE_HEADER.lower() not in sent_names
    assert RUNNER_TUNNEL_TOKEN_HEADER.lower() not in sent_names
    verdict = await client.post(
        urlsplit(popup_request.full_url).path,
        content=popup_request.data,
        headers=dict(popup_request.header_items()),
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


async def test_a_popup_verdict_passes_only_without_the_sessions_credential(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A session credential marks an agent, so the popup drops it from what its config holds.

    With it, the verdict is refused like any agent's answer; without it, the same verdict
    resolves the prompt as the person's.
    """
    agent = await create_test_agent(client, "test-resolve-url-cost-popup-credential")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)
    server_url = "http://omnigent.test"
    configured = {
        **databricks_request_headers(server_url, bearer_token="popup-token"),
        SESSION_CREDENTIAL_HEADER: "a" * 64,
    }
    sent: list[urllib_request.Request] = []

    def _capture_urlopen(req: urllib_request.Request, timeout: float) -> contextlib.nullcontext:
        sent.append(req)
        return contextlib.nullcontext()

    monkeypatch.setattr(
        native_cost_popup,
        "request",
        SimpleNamespace(Request=urllib_request.Request, urlopen=_capture_urlopen),
    )
    for headers in (configured, native_cost_popup.person_verdict_headers(configured)):
        native_cost_popup._post_verdict(
            ap_server_url=server_url,
            auth_headers=headers,
            session_id=session_id,
            elicitation_id=elicitation_id,
            action="accept",
        )
    with_credential, as_sent = sent

    refused = await client.post(
        urlsplit(with_credential.full_url).path,
        content=with_credential.data,
        headers=dict(with_credential.header_items()),
    )
    assert refused.status_code == 403
    assert "Agents cannot answer approval prompts" in refused.text
    assert SESSION_CREDENTIAL_HEADER.lower() not in {
        name.lower() for name, _ in as_sent.header_items()
    }
    verdict = await client.post(
        urlsplit(as_sent.full_url).path,
        content=as_sent.data,
        headers=dict(as_sent.header_items()),
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


def test_approval_refusal_treats_a_non_http_context_as_an_agent() -> None:
    """Only a person's HTTP request may answer; any other caller context is refused."""
    from omnigent.errors import OmnigentError
    from omnigent.server.routes.scheduled_task_permissions import refuse_agent_approval

    with pytest.raises(OmnigentError, match="Agents cannot answer approval prompts"):
        refuse_agent_approval(SimpleNamespace(headers={}))


async def test_approval_event_allows_person_caller(client: httpx.AsyncClient) -> None:
    """
    The in-band ``approval`` event resolves a parked prompt for a person.

    Clients that still post the legacy event keep working; only agent calls are refused.
    """
    agent = await create_test_agent(client, "test-approval-event-person")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    verdict = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": elicitation_id, "action": "accept"}},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


@_FACTORY_STATES
async def test_approval_event_refuses_agent_on_own_prompt(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    factory_enabled: bool,
) -> None:
    """
    An agent cannot resolve its own prompt through the ``approval`` event either.

    The event path reaches the same resolver as the URL endpoint, so it must refuse
    agents too, or the URL refusal would be a bypass.
    """
    _set_factory(app, factory_enabled)
    agent = await create_test_agent(client, "test-approval-event-agent-refused")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)
    runner_headers = _agent_sessions_on_runner(db_uri, session_id)
    _record_runner_forwards(monkeypatch)

    refused = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": elicitation_id, "action": "accept"}},
        headers={**runner_headers, ORCHESTRATION_SOURCE_HEADER: session_id},
    )
    assert refused.status_code == 403, refused.text
    assert "Agents cannot answer approval prompts" in refused.text
    assert not hook_task.done(), "an agent's approval event resolved its own prompt"
    assert pending_elicitations.count_for(session_id) == 1

    verdict = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": elicitation_id, "action": "accept"}},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


def _runner_side_request(
    elicitation_id: str, *, target_session_id: str | None = None
) -> dict[str, Any]:
    """
    A runner-side approval request as the session stream publishes it.

    :param elicitation_id: Correlation id, e.g. ``"elicit_runner_side"``.
    :param target_session_id: Child session a mirrored copy names, e.g.
        ``"conv_child123"``; ``None`` for the session's own prompt.
    :returns: The ``response.elicitation_request`` event.
    """
    params: dict[str, Any] = {
        "message": "Run the shell command?",
        "phase": "tool_call",
        "policy_name": "example-policy",
    }
    if target_session_id is not None:
        params["target_session_id"] = target_session_id
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": params,
    }


def _record_runner_forwards(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """
    Record each approval the server forwards to a runner, in place of a live runner.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: The list that fills with ``{"path", "json"}`` for every forwarded post.
    """
    forwards: list[dict[str, Any]] = []

    class _RunnerRecorder:
        async def post(self, path: str, *, json: dict[str, Any], timeout: float) -> None:
            forwards.append({"path": path, "json": json})

    async def _client_for(
        session_id: str, runner_router: Any, *, for_control: bool = False
    ) -> _RunnerRecorder:
        return _RunnerRecorder()

    monkeypatch.setattr(session_helpers, "_get_runner_client", _client_for)
    return forwards


async def test_resolve_url_forwards_runner_verdict_only_to_owning_session(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A runner-side prompt is answered only through the session it is pending on.

    A runner can host several sessions and keys its parked approvals by id alone,
    so a verdict posted under another session must not reach the runner.
    """
    agent = await create_test_agent(client, "test-resolve-url-runner-owner")
    owner = await _create_session(client, agent["id"])
    other = await _create_session(client, agent["id"])
    elicitation_id = "elicit_runner_side_owner"
    pending_elicitations.record_publish(owner, _runner_side_request(elicitation_id))
    forwards = _record_runner_forwards(monkeypatch)

    cross = await client.post(
        f"/v1/sessions/{other}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert cross.status_code == 202, cross.text
    assert forwards == []

    owned = await client.post(
        f"/v1/sessions/{owner}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert owned.status_code == 202, owned.text
    assert forwards == [
        {
            "path": f"/v1/sessions/{owner}/events",
            "json": {
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "accept"},
            },
        }
    ]


async def test_resolve_url_does_not_forward_mirrored_child_prompt(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An ancestor's mirror of a child's runner-side prompt is not the parent's to answer.

    The parent's stream lists the child's prompt with the child as its target. Only
    the child's own URL forwards the verdict to the runner.
    """
    agent = await create_test_agent(client, "test-resolve-url-runner-mirror")
    parent = await _create_session(client, agent["id"])
    child = _create_child_session(db_uri, parent_id=parent, agent_id=agent["id"])
    elicitation_id = "elicit_runner_side_mirror"
    pending_elicitations.record_publish(child, _runner_side_request(elicitation_id))
    pending_elicitations.record_publish(
        parent, _runner_side_request(elicitation_id, target_session_id=child)
    )
    forwards = _record_runner_forwards(monkeypatch)

    via_parent = await client.post(
        f"/v1/sessions/{parent}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert via_parent.status_code == 202, via_parent.text
    assert forwards == []

    via_child = await client.post(
        f"/v1/sessions/{child}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept"},
    )
    assert via_child.status_code == 202, via_child.text
    assert [forward["path"] for forward in forwards] == [f"/v1/sessions/{child}/events"]


# ── GET /sessions/{id}/elicitations/{eid} (approval page) ────


async def test_elicitation_page_returns_pending_json(
    client: httpx.AsyncClient,
) -> None:
    """
    The elicitation GET endpoint returns JSON with ``status: "pending"``
    and the policy context when the elicitation is still outstanding.
    """
    agent = await create_test_agent(client, "test-elicit-page-pending")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    resp = await client.get(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}",
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "pending"
    assert "message" in data
    assert "phase" in data
    assert "policy_name" in data

    # Clean up: resolve so the hook doesn't leak.
    await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "decline"},
    )
    await hook_task


async def test_elicitation_page_returns_resolved_json(
    client: httpx.AsyncClient,
) -> None:
    """
    When the elicitation has already been resolved (or the id is unknown),
    the endpoint returns ``status: "resolved"`` with no policy fields.
    """
    agent = await create_test_agent(client, "test-elicit-page-resolved")
    session_id = await _create_session(client, agent["id"])

    resp = await client.get(
        f"/v1/sessions/{session_id}/elicitations/elicit_unknown_id",
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "resolved"
    assert "message" not in data


async def test_elicitation_page_unknown_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    """
    Requesting the page for a nonexistent session returns 404.
    """
    resp = await client.get(
        "/v1/sessions/1d0b12236c77f69f5073a53583de1a3f/elicitations/elicit_nope",
    )
    assert resp.status_code == 404, resp.text


async def test_elicitation_page_cross_user_forbidden(
    auth_client: httpx.AsyncClient,
) -> None:
    """
    A non-owner cannot view the approval page when auth is active.
    """
    agent = await create_test_agent(auth_client, user="alice@example.com")
    session_id = await _create_session(auth_client, agent["id"], user="alice@example.com")

    resp = await auth_client.get(
        f"/v1/sessions/{session_id}/elicitations/elicit_whatever",
        headers={"X-Forwarded-Email": "bob@example.com"},
    )
    assert resp.status_code in (403, 404), resp.text


# ── _mcp_input_required_response URL mode ─────────────


def test_mrtr_response_url_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    When ``_ELICITATION_MODE`` is ``"url"`` and ``session_id`` is
    provided, the MRTR ``InputRequiredResult`` params carry
    ``mode: "url"`` and the approval page path.
    """

    monkeypatch.setattr("omnigent.server.routes.sessions._ELICITATION_MODE", "url")

    from omnigent.server.routes.sessions import _mcp_input_required_response

    resp = _mcp_input_required_response(
        rpc_id=1,
        elicitation_id="elicit_abc",
        message="Approve?",
        request_state='{"elicitation_id":"elicit_abc","session_id":"0099dc8be6d82871e2e450424d46d1b7"}',
        session_id="0099dc8be6d82871e2e450424d46d1b7",
    )
    body = json.loads(resp.body)
    params = body["result"]["inputRequests"]["elicit_abc"]["params"]
    assert params["mode"] == "url"
    assert params["url"] == "/approve/0099dc8be6d82871e2e450424d46d1b7/elicit_abc"
    assert params["message"] == "Approve?"


def test_mrtr_response_form_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    When ``_ELICITATION_MODE`` is ``"form"``, the MRTR response stays
    in form mode with no ``url`` field.
    """

    monkeypatch.setattr("omnigent.server.routes.sessions._ELICITATION_MODE", "form")

    from omnigent.server.routes.sessions import _mcp_input_required_response

    resp = _mcp_input_required_response(
        rpc_id=1,
        elicitation_id="elicit_abc",
        message="Approve?",
        request_state="{}",
        session_id="0099dc8be6d82871e2e450424d46d1b7",
    )
    body = json.loads(resp.body)
    params = body["result"]["inputRequests"]["elicit_abc"]["params"]
    assert params["mode"] == "form"
    assert "url" not in params


def test_mrtr_response_no_session_id_stays_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Without ``session_id``, the MRTR response uses form mode regardless
    of the elicitation mode config.
    """

    monkeypatch.setattr("omnigent.server.routes.sessions._ELICITATION_MODE", "url")

    from omnigent.server.routes.sessions import _mcp_input_required_response

    resp = _mcp_input_required_response(
        rpc_id=1,
        elicitation_id="elicit_abc",
        message="Approve?",
        request_state="{}",
    )
    body = json.loads(resp.body)
    params = body["result"]["inputRequests"]["elicit_abc"]["params"]
    assert params["mode"] == "form"
    assert "url" not in params
