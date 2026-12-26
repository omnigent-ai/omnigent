"""
Integration tests for ``POST /v1/sessions/{id}/hooks/permission-request``.

The endpoint receives Claude Code's ``PermissionRequest`` HTTP hook
payload (when ``omnigent claude`` wraps the native TUI), parks
the call on the same in-memory elicitation registry the claude-sdk
path uses, emits an SSE event for the web UI's :file:`ApprovalCard`,
and returns Claude's expected ``hookSpecificOutput`` decision JSON
once the UI verdict arrives.

Tests cover three round-trips:

- Allow: the UI resolves the elicitation via a session
  ``approval`` event → endpoint returns
  ``decision.behavior == "allow"``.
- Deny: same path but the UI declines → ``decision.behavior == "deny"``.
- Timeout: nobody resolves the elicitation → endpoint returns
  ``200`` with empty body so Claude defers to its TUI prompt
  (fail-ask).

Uses the shared ``client`` fixture from ``tests/server/conftest.py``
(real stores + mock LLM) so the tests exercise the real route →
``_harness_elicitation_registry`` → SSE-publish pipeline.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from omnigent.harnesses.codex_native.elicitation import codex_elicitation_id
from omnigent.native.elicitation_reattach import (
    HELD_POLL_READ_TIMEOUT_S,
    PRE_RESOLVED_ELICITATION_TTL_S,
)
from omnigent.planes.routes import iter_effective_routes, original_route
from omnigent.runtime import session_stream
from omnigent.server._elicitation_registry import (
    _harness_pre_resolved_elicitations,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.routes import sessions as sessions_route
from tests.budgets import budget
from tests.server.helpers import create_session_for_agent as _create_session
from tests.server.helpers import create_test_agent, start_session_stream_collector
from tests.server.helpers import policy_tool_call_request as _policy_tool_call_request

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def held_repark_grace(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Event]:
    """Hold deferred cleanup until the gap-verdict scenario has finished."""
    from omnigent.server.routes._sessions import orchestration

    grace_started = asyncio.Event()
    release_grace = asyncio.Event()

    async def wait_for_grace(delay: float) -> None:
        if delay == sessions_route._HARNESS_ELICITATION_REPARK_GRACE_S:
            grace_started.set()
            await release_grace.wait()
        else:
            await asyncio.sleep(delay)

    monkeypatch.setattr(
        orchestration,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "sleep": wait_for_grace}),
    )
    try:
        yield grace_started
    finally:
        release_grace.set()
        for task in set(sessions_route._deferred_elicitation_clear_tasks):
            await asyncio.wait_for(task, timeout=budget(5.0))


async def _drain_until_elicitation(
    session_id: str,
    *,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """
    Block on the session SSE stream until a
    ``response.elicitation_request`` event arrives, then return the
    full event dict.

    The endpoint publishes the SSE event before parking on the
    elicitation future, so subscribing here is the simplest way to
    learn the id without monkey-patching ``uuid``. Returning the
    whole event lets callers also inspect the params block for the
    Claude-native extras (``cwd``, ``permission_mode``).

    :param session_id: Session to subscribe to.
    :param timeout_s: Maximum seconds to wait for the elicitation
        event before failing the test.
    :returns: The captured elicitation_request event dict.
    """
    async with asyncio.timeout(timeout_s):
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                elicitation_id = event.get("elicitation_id")
                assert isinstance(elicitation_id, str) and elicitation_id, (
                    f"elicitation event missing id: {event!r}"
                )
                return event
    raise AssertionError("subscribe loop ended without an elicitation event")


async def _post_approval(
    client: httpx.AsyncClient,
    session_id: str,
    elicitation_id: str,
    action: str,
    content: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
) -> httpx.Response:
    """
    Resolve a published elicitation through the session event API.

    :param client: Test HTTP client.
    :param session_id: Session that emitted the elicitation.
    :param elicitation_id: Elicitation id from the stream event,
        e.g. ``"elicit_abc123"``.
    :param action: MCP ``ElicitResult.action`` literal,
        e.g. ``"accept"`` or ``"decline"``.
    :param content: Optional MCP ``ElicitResult.content`` payload.
    :param meta: Optional MCP ``_meta`` payload, e.g. a persistence
        choice ``{"persist": "always"}``.
    :returns: The HTTP response from the session event route.
    """
    data: dict[str, Any] = {"elicitation_id": elicitation_id, "action": action}
    if content is not None:
        data["content"] = content
    if meta is not None:
        data["_meta"] = meta
    return await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "approval",
            "data": data,
        },
    )


async def _claude_permission_payload(tool_name: str = "Bash") -> dict[str, Any]:
    """
    Build a realistic Claude PermissionRequest hook body.

    :param tool_name: Tool Claude wants to call.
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


@pytest.mark.parametrize("harness", [None, "claude-native"])
async def test_permission_request_hook_allow_round_trip(
    client: httpx.AsyncClient,
    harness: str | None,
) -> None:
    """
    UI approves Claude's permission request → endpoint returns
    ``decision.behavior == "allow"`` in the Claude hookSpecificOutput
    shape.

    Failure modes this catches: the SSE event is never emitted (UI
    never sees the request, can't approve); the elicitation registry
    doesn't park the future (verdict comes in but the endpoint never
    wakes); the verdict→decision mapping returns the wrong literal.
    """
    agent = await create_test_agent(
        client,
        "test-permission-allow",
        executor={"type": "omnigent", "config": {"harness": harness}} if harness else None,
    )
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    # Fire the hook POST and the verdict event concurrently — the hook
    # parks on the registry, the verdict resolves it. Subscribing to
    # the session stream is how we learn the elicitation id.
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    # Give the subscriber a moment to register before the publisher
    # fires (publish is broadcast-to-current-subscribers — pre-subscribe
    # events are lost).
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    assert event["params"]["message"] == "Claude wants to call **Bash**"
    assert event["params"]["policy_name"] == "claude_native_permission"
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "allow"},
        }
    }


@pytest.mark.parametrize("tool_name", ["Bash", "Write", "AskUserQuestion", "ExitPlanMode"])
@pytest.mark.parametrize("action", ["accept", "decline"])
@pytest.mark.parametrize(
    ("vendor", "supplies_id"), [("kimi", True), ("devin", True), ("devin", False)]
)
async def test_permission_request_hook_preserves_native_verdict(
    client: httpx.AsyncClient,
    tool_name: str,
    action: str,
    vendor: str,
    supplies_id: bool,
) -> None:
    """Kimi and Devin keep their cards and supported verdicts, including older Devin hooks."""
    agent = await create_test_agent(
        client,
        "test-permission-native-id",
        executor={"type": "omnigent", "config": {"harness": f"{vendor}-native"}},
    )
    session_id = await _create_session(client, agent["id"])
    elicitation_id = f"elicit_{vendor}_" + "0" * 32
    payload = await _claude_permission_payload(tool_name)
    payload["permission_suggestions"] = [
        {"type": "addDirectories", "directories": ["/tmp/project"], "destination": "session"}
    ]
    if supplies_id:
        payload["_omnigent_elicitation_id"] = elicitation_id
    if tool_name == "AskUserQuestion":
        payload["tool_input"] = {
            "questions": [{"question": "Continue?", "header": "Next", "options": []}]
        }
    elif tool_name == "ExitPlanMode":
        payload["tool_input"] = {"plan": "Run the tests."}

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # The published card uses the client-supplied id verbatim (not 400, not a
    # server-minted replacement).
    if supplies_id:
        assert event["elicitation_id"] == elicitation_id
    else:
        elicitation_id = event["elicitation_id"]
    params = event["params"]
    assert params["message"] == f"{vendor.capitalize()} wants to call **{tool_name}**"
    assert params["policy_name"] == f"{vendor}_native_permission"
    for extra in (
        "allow_auto_mode",
        "allow_all_edits",
        "remember_scope",
        "permission_directories",
        "ask_user_question",
        "exit_plan_mode",
        "file_edit",
    ):
        assert extra not in params
    verdict = await _post_approval(
        client,
        session_id,
        elicitation_id,
        action,
        {
            "allow_auto_mode": True,
            "allow_all_edits": True,
            "remember": True,
            "allow_directories": True,
            "feedback": "Wait",
        },
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json()["hookSpecificOutput"]["decision"] == {
        "behavior": "allow" if action == "accept" else "deny",
        **({"message": "Wait"} if action == "decline" else {}),
    }


@pytest.mark.parametrize(
    ("harness", "labels", "override", "hook_vendor"),
    [
        ("codex-native", {}, None, "claude"),
        ("codex-native", {}, None, None),
        (None, {"omnigent.wrapper": "codex-native-ui"}, None, "claude"),
        ("claude-native", {"omnigent.wrapper": "claude-code-native-ui"}, "codex-native", "claude"),
        ("pi-native", {}, None, "claude"),
        ("claude-native", {}, None, "kimi"),
        ("kimi-native", {}, None, "claude"),
        ("devin-native", {}, None, "claude"),
        ("devin-native", {}, None, "kimi"),
        ("claude-native", {}, None, "devin"),
        ("codex-native", {}, None, "devin"),
    ],
)
async def test_permission_request_hook_rejects_mismatched_native_harness(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    harness: str | None,
    labels: dict[str, str],
    override: str | None,
    hook_vendor: str | None,
) -> None:
    """A stale callback must not publish an approval into another native harness's session."""
    monkeypatch.setattr(sessions_route, "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S", 0.01)
    agent = await create_test_agent(
        client,
        "test-permission-mismatch",
        executor={"type": "omnigent", "config": {"harness": harness}} if harness else None,
    )
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": labels, "harness_override": override},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    payload = await _claude_permission_payload()
    if hook_vendor is not None:
        payload["_omnigent_elicitation_id"] = f"elicit_{hook_vendor}_" + "0" * 32
    collector = await start_session_stream_collector(session_id)
    try:
        response = await client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request", json=payload
        )
        assert response.status_code == 409, response.text
        assert "permission hook does not match" in response.text
        await collector.assert_no_event(within=0.01)
    finally:
        await collector.stop()


async def test_permission_hook_concurrent_sessions_cannot_claim_same_id(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent metadata reads must not let two sessions claim the same approval id."""
    from omnigent.server.routes.sessions import routes_hooks

    agent = await create_test_agent(client, "test-permission-concurrent-owner")
    session_ids = [await _create_session(client, agent["id"]) for _ in range(2)]
    collectors = [await start_session_stream_collector(sid) for sid in session_ids]
    barrier = threading.Barrier(2)
    original = routes_hooks._resolve_harness

    def resolve_together(*args: Any, **kwargs: Any) -> str | None:
        harness = original(*args, **kwargs)
        barrier.wait(timeout=5)
        return harness

    monkeypatch.setattr(routes_hooks, "_resolve_harness", resolve_together)
    monkeypatch.setattr(sessions_route, "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S", 1.0)
    elicitation_id = "elicit_claude_" + "1" * 32
    payload = {**(await _claude_permission_payload()), "_omnigent_elicitation_id": elicitation_id}
    tasks = [
        asyncio.create_task(
            client.post(f"/v1/sessions/{sid}/hooks/permission-request", json=payload)
        )
        for sid in session_ids
    ]
    try:
        done, pending = await asyncio.wait(tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == len(pending) == 1
        rejected = done.pop()
        assert rejected.result().status_code == 400, rejected.result().text
        rejected_index = tasks.index(rejected)
        await collectors[rejected_index].assert_no_event(within=0.01)
        accepted = pending.pop()
        accepted_index = tasks.index(accepted)
        event = await collectors[accepted_index].next_event()
        assert event["elicitation_id"] == elicitation_id
        verdict = await _post_approval(
            client, session_ids[accepted_index], elicitation_id, "accept"
        )
        assert verdict.status_code == 202, verdict.text
        response = await accepted
        assert response.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for collector in collectors:
            await collector.stop()


async def test_cursor_permission_request_hook_allow_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    cursor-native TUI prompt → web ApprovalCard → accept → verdict.

    The runner-side mirror (``omnigent.harnesses.cursor_native.permissions``) POSTs a
    detected cursor TUI approval prompt to
    ``/hooks/cursor-permission-request``; the route publishes a
    ``response.elicitation_request`` (phase ``pre_tool_use``, policy
    ``cursor_native_permission``, carrying the runner-minted elicitation id and
    the rendered command preview) and parks on the same harness-elicitation
    registry the Claude hook uses, then returns the MCP ``ElicitationResult``
    once the UI answers. This is the cursor-native analog of
    ``test_permission_request_hook_allow_round_trip``.

    Catches: the SSE event never emitted (the card never renders); the
    runner-minted id not preserved (the runner can't correlate its verdict); the
    park/resolve plumbing not wired (the POST never wakes on the UI verdict).
    """
    agent = await create_test_agent(client, "test-cursor-permission-allow")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = f"elicit_cursor_{session_id}_deadbeef"
    payload = {
        "elicitation_id": elicitation_id,
        "operation_type": "shell",
        "message": "Run this command?",
        "content_preview": "echo hi > out.txt",
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/cursor-permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # The runner-minted id is preserved end-to-end, and the card carries the
    # cursor-native rendering extras.
    assert event["elicitation_id"] == elicitation_id
    params = event["params"]
    assert params["message"] == "Run this command?"
    assert params["phase"] == "pre_tool_use"
    assert params["policy_name"] == "cursor_native_permission"
    assert params["content_preview"] == "echo hi > out.txt"

    verdict = await _post_approval(client, session_id, elicitation_id, "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"action": "accept"}


async def test_qwen_permission_request_hook_allow_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    qwen-native TUI ``can_use_tool`` → web ApprovalCard → accept → verdict.

    The runner-side mirror (``omnigent.harnesses.qwen_native.permissions``) reads a
    ``can_use_tool`` control request off qwen's ``--json-file`` and POSTs it to
    the generic ``/hooks/native-permission-request`` (shared with hermes-/goose-
    native) with ``agent="qwen"`` + ``policy_name="qwen_native_permission"``; the
    route publishes a ``response.elicitation_request`` (phase ``pre_tool_use``,
    the qwen policy name, carrying the runner-minted elicitation id and the
    rendered tool preview) and parks on the same harness-elicitation registry the
    Claude/Cursor hooks use, then returns the MCP ``ElicitationResult`` once the
    UI answers. The qwen-native analog of
    ``test_cursor_permission_request_hook_allow_round_trip``.
    """
    agent = await create_test_agent(client, "test-qwen-permission-allow")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = f"elicit_qwen_{session_id}_r1"
    payload = {
        "elicitation_id": elicitation_id,
        "agent": "qwen",
        "policy_name": "qwen_native_permission",
        "operation_type": "run_shell_command",
        "message": "qwen wants to run run_shell_command",
        "content_preview": "echo hi > out.txt",
        "ask_user_question": {"questions": [{"id": "0", "question": "Continue?", "options": []}]},
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/native-permission-request",
            json=payload,
        )
    )

    event = await drain_task
    assert event["elicitation_id"] == elicitation_id
    params = event["params"]
    assert params["message"] == "qwen wants to run run_shell_command"
    assert params["phase"] == "pre_tool_use"
    assert params["policy_name"] == "qwen_native_permission"
    assert params["content_preview"] == "echo hi > out.txt"
    assert params["ask_user_question"] == payload["ask_user_question"]

    verdict = await _post_approval(client, session_id, elicitation_id, "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"action": "accept"}


@pytest.mark.parametrize(
    ("policy_name", "expected_forwards"),
    [
        ("codex_native_hook_review", []),
        ("qwen_native_permission", [{"type": "interrupt"}]),
    ],
)
async def test_native_permission_decline_hook_review_does_not_interrupt(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    policy_name: str,
    expected_forwards: list[dict[str, Any]],
) -> None:
    from omnigent.server.routes.sessions import routes_hooks

    forwarded: list[dict[str, Any]] = []

    async def record_forward(
        _session_id: str, _router: object, event: dict[str, Any], **_kwargs: object
    ) -> None:
        forwarded.append(event)

    monkeypatch.setattr(routes_hooks, "_forward_session_change_to_runner", record_forward)
    agent = await create_test_agent(client, "test-native-permission-decline")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = f"elicit_native_{session_id}_test"
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/native-permission-request",
            json={"elicitation_id": elicitation_id, "policy_name": policy_name},
        )
    )
    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "decline")
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json() == {"action": "decline"}
    assert forwarded == expected_forwards


async def test_cursor_permission_request_hook_stamps_ask_user_question_extra(
    client: httpx.AsyncClient,
) -> None:
    """
    cursor ``AskQuestion`` → the structured ``ask_user_question`` extra is
    published on the elicitation params (uncapped), so the web UI renders the
    interactive form from it rather than parsing the ≤1024-char content_preview.

    Catches: a multi-question payload silently dropped (web falls back to the
    raw approve/reject card); the extra not surviving the params round-trip.
    """
    agent = await create_test_agent(client, "test-cursor-askquestion")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = f"elicit_cursor_{session_id}_q1"
    ask_user_question = {
        "questions": [
            {
                "id": "demo_topic",
                "question": "What kind of example would you like to see?",
                "options": [
                    {"label": "A coding-related question"},
                    {"label": "A workflow question"},
                ],
                "multiSelect": False,
            }
        ]
    }
    payload = {
        "elicitation_id": elicitation_id,
        "operation_type": "question",
        "message": "AskQuestion Demo",
        "content_preview": "AskUserQuestion({...})",
        "ask_user_question": ask_user_question,
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/cursor-permission-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["policy_name"] == "cursor_native_permission"
    # The structured payload rode through verbatim as the params extra.
    assert params["ask_user_question"] == ask_user_question

    verdict = await _post_approval(client, session_id, elicitation_id, "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text


async def test_top_level_elicitations_route_is_not_mounted(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    """
    Omnigent no longer exposes ``POST /v1/elicitations/{id}``.

    Approval verdicts must travel through the session event route so
    they share normal session scoping and authorization. If the AP
    router gets mounted again, this test turns red immediately.

    Checked two ways so the guard holds regardless of the environment:

    - Route table (``app`` fixture): no ``APIRoute`` declares the
      legacy ``POST /v1/elicitations/{elicitation_id}`` path. This
      catches an exact re-mount even if its handler would 404 at
      runtime, and is independent of which static assets are present.
    - HTTP (``client`` fixture, same app): the live response is
      ``404`` *or* ``405``. The status varies by environment because
      ``create_app`` mounts a catch-all SPA at ``/`` only when a local
      web-ui build exists at ``omnigent/server/static/web-ui/index.html``
      (a gitignored dev artifact, absent on main/CI/fresh clones).
      With no build the unmatched POST is a plain ``404``; with the
      build present Starlette's ``StaticFiles`` matches the path but
      rejects the non-GET method with ``405``. Either way no handler
      ran. A re-mounted legacy route would instead run its handler and
      return ``400`` (missing ``response_id`` for this body), ``501``,
      or ``2xx`` — never ``404``/``405`` — so both assertions still
      bite.
    """
    assert not any(
        isinstance(original_route(route), APIRoute)
        and route.path == "/v1/elicitations/{elicitation_id}"
        and "POST" in (route.methods or ())
        for route in iter_effective_routes(app.routes)
    ), "legacy POST /v1/elicitations/{elicitation_id} route is mounted again"

    resp = await client.post(
        "/v1/elicitations/elicit_removed",
        json={"action": "accept"},
    )
    assert resp.status_code in (404, 405), resp.text


async def test_permission_request_hook_deny_round_trip(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    UI declines Claude's permission request → endpoint returns
    ``decision.behavior == "deny"``.

    Mirrors the allow test but the verdict carries
    ``action: "decline"``. If this regresses, Claude proceeds with
    tools the user explicitly rejected.
    """
    agent = await create_test_agent(client, "test-permission-deny")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="Edit")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    from omnigent.runner import create_runner_app
    from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
    from tests.runner.helpers import NullServerClient

    harness = _ScriptedHarnessClient([])
    runner = create_runner_app(
        process_manager=cast(Any, _FakeProcessManager(harness)),
        server_client=cast(Any, NullServerClient()),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=runner), base_url="http://runner"
    ) as runner_client:
        monkeypatch.setattr(
            sessions_route, "_get_runner_client", AsyncMock(return_value=runner_client)
        )
        verdict = await _post_approval(client, session_id, event["elicitation_id"], "decline")
    assert [item["type"] for item in harness.patched_events] == ["interrupt", "approval"]
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["hookSpecificOutput"]["decision"]["behavior"] == "deny"


@pytest.mark.parametrize(
    ("tool_name", "permission_mode", "standalone"),
    [
        ("Edit", "auto", False),
        ("Edit", "acceptEdits", False),
        ("Write", "default", True),
        ("Bash", "default", False),
    ],
)
async def test_permission_request_hook_directory_grant_round_trip(
    client: httpx.AsyncClient, tool_name: str, permission_mode: str, standalone: bool
) -> None:
    """Offer both symlink spellings and grant only that scope without changing modes."""
    agent = await create_test_agent(client, "test-permission-directories")
    session_id = await _create_session(client, agent["id"])
    directories = ["/home/test/worktrees/branch", "/mnt/worktrees/branch"]
    update = {"type": "addDirectories", "directories": directories, "destination": "session"}
    payload = await _claude_permission_payload(tool_name)
    payload.update(
        permission_mode=permission_mode,
        agent_id="native-child",
        tool_input=(
            {"command": f"cd {directories[0]} && pwd"}
            if tool_name == "Bash"
            else {"file_path": directories[0] + "/fixture.txt"}
        ),
        permission_suggestions=[
            {"type": "setMode", "mode": "acceptEdits", "destination": "session"},
            update,
        ],
    )
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    event = await drain_task
    assert event["params"]["permission_directories"] == directories
    assert not {"allow_auto_mode", "allow_all_edits", "remember_scope"} & event["params"].keys()
    elicitation_url = f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}"
    pending = await client.get(elicitation_url)
    assert pending.status_code == 200, pending.text
    assert pending.json()["permission_directories"] == directories
    content = {
        "allow_directories": True,
        "permission_directories": ["/"],
        "directories": ["/"],
        "allow_auto_mode": True,
        "allow_all_edits": True,
        "remember": True,
    }
    if standalone:
        verdict = await client.post(
            elicitation_url + "/resolve", json={"action": "accept", "content": content}
        )
    else:
        verdict = await _post_approval(
            client, session_id, event["elicitation_id"], "accept", content
        )
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json()["hookSpecificOutput"]["decision"] == {
        "behavior": "allow",
        "updatedPermissions": [update],
    }


@pytest.mark.parametrize(
    ("action", "content"),
    [
        ("accept", None),
        ("accept", {"allow_auto_mode": True, "allow_all_edits": True, "remember": True}),
        ("accept", {"allow_directories": "true"}),
        ("accept", {"allow_directories": 1}),
        ("decline", {"allow_directories": True}),
    ],
)
async def test_permission_request_hook_directory_grant_requires_explicit_accept(
    client: httpx.AsyncClient, action: str, content: dict[str, Any] | None
) -> None:
    """Neither a one-shot verdict nor other approval controls install directory grants."""
    agent = await create_test_agent(client, "test-permission-directories-explicit")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload("Edit")
    payload["permission_suggestions"] = [
        {"type": "addDirectories", "directories": ["/mnt/project"], "destination": "session"}
    ]
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], action, content)
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json()["hookSpecificOutput"]["decision"] == {
        "behavior": "allow" if action == "accept" else "deny"
    }


@pytest.mark.parametrize("read_suggestion", [False, True])
async def test_permission_request_hook_directory_grant_cannot_be_forged(
    client: httpx.AsyncClient, read_suggestion: bool
) -> None:
    """A read rule or absent suggestions cannot become a directory grant from client input."""
    agent = await create_test_agent(client, "test-permission-directories-forged")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload("Read" if read_suggestion else "Edit")
    if read_suggestion:
        payload["permission_suggestions"] = [
            {
                "type": "addRules",
                "rules": [{"toolName": "Read", "ruleContent": "/mnt/project/**"}],
                "behavior": "allow",
                "destination": "session",
            }
        ]
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    event = await drain_task
    assert "permission_directories" not in event["params"]
    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        {"allow_directories": True, "permission_directories": ["/"]},
    )
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json()["hookSpecificOutput"]["decision"] == {"behavior": "allow"}


@pytest.mark.parametrize(
    ("tool_name", "permission_mode"),
    [
        ("Bash", "default"),
        ("Edit", "default"),
        ("Write", "default"),
        ("MultiEdit", "default"),
        ("NotebookEdit", "default"),
        ("WebFetch", "default"),
        ("mcp__example__tool", "default"),
        ("Bash", "acceptEdits"),
        ("Bash", None),
    ],
)
async def test_permission_request_hook_auto_mode_round_trip(
    client: httpx.AsyncClient, tool_name: str, permission_mode: str | None
) -> None:
    agent = await create_test_agent(client, "test-permission-auto-mode")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name=tool_name)
    if permission_mode is None:
        payload.pop("permission_mode")
    else:
        payload["permission_mode"] = permission_mode
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )

    event = await drain_task
    assert event["params"]["allow_auto_mode"] is True
    verdict = await _post_approval(
        client, session_id, event["elicitation_id"], "accept", {"allow_auto_mode": True}
    )
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json()["hookSpecificOutput"]["decision"] == {
        "behavior": "allow",
        "updatedPermissions": [{"type": "setMode", "mode": "auto", "destination": "session"}],
    }


@pytest.mark.parametrize(
    ("tool_name", "permission_mode"),
    [
        ("AskUserQuestion", "default"),
        ("ExitPlanMode", "plan"),
        ("Bash", "plan"),
        ("Bash", "auto"),
        ("Bash", "bypassPermissions"),
        ("Bash", "dontAsk"),
        ("Bash", "unknown"),
    ],
)
async def test_permission_request_hook_ineligible_auto_mode_not_offered_or_honored(
    client: httpx.AsyncClient, tool_name: str, permission_mode: str
) -> None:
    agent = await create_test_agent(client, "test-permission-auto-mode-ineligible")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name=tool_name)
    payload["permission_mode"] = permission_mode
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )

    event = await drain_task
    assert "allow_auto_mode" not in event["params"]
    verdict = await _post_approval(
        client, session_id, event["elicitation_id"], "accept", {"allow_auto_mode": True}
    )
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    decision = response.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    if tool_name == "ExitPlanMode":
        assert decision["updatedPermissions"] == [
            {"type": "setMode", "mode": "default", "destination": "session"}
        ]
    else:
        assert "updatedPermissions" not in decision


@pytest.mark.parametrize(
    ("action", "content"),
    [
        ("accept", None),
        ("accept", {"allow_auto_mode": False}),
        ("accept", {"allow_auto_mode": "true"}),
        ("accept", {"allow_auto_mode": 1}),
        ("decline", {"allow_auto_mode": True}),
    ],
)
async def test_permission_request_hook_auto_mode_requires_explicit_accept(
    client: httpx.AsyncClient, action: str, content: dict[str, Any] | None
) -> None:
    agent = await create_test_agent(client, "test-permission-auto-mode-explicit")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )

    event = await drain_task
    assert event["params"]["allow_auto_mode"] is True
    verdict = await _post_approval(client, session_id, event["elicitation_id"], action, content)
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    decision = response.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == ("allow" if action == "accept" else "deny")
    assert "updatedPermissions" not in decision


@pytest.mark.parametrize("tool_name", ["Bash", "Edit"])
async def test_permission_request_hook_auto_mode_not_overwritten_by_other_approval_flags(
    client: httpx.AsyncClient, tool_name: str
) -> None:
    agent = await create_test_agent(client, "test-permission-auto-mode-precedence")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name=tool_name)
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )

    event = await drain_task
    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        {"allow_auto_mode": True, "allow_all_edits": True, "remember": True},
    )
    assert verdict.status_code == 202, verdict.text
    response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json()["hookSpecificOutput"]["decision"]["updatedPermissions"] == [
        {"type": "setMode", "mode": "auto", "destination": "session"}
    ]


async def test_permission_request_hook_allow_all_edits_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Edit-tool prompt: the endpoint stamps ``allow_all_edits`` on the
    published params, and resolving with ``content.allow_all_edits``
    makes the decision carry a ``setMode`` permission update that
    switches the session into ``acceptEdits`` mode.

    This is the web equivalent of Claude Code's native shift+tab
    "auto-accept edits" toggle. Failure modes this catches: the gate
    doesn't recognize ``Edit`` as an edit tool (button never offered);
    the verdict→decision mapping drops ``updatedPermissions`` (the
    session never switches mode, so the button silently degrades to a
    plain Approve); the ``setMode`` entry has the wrong field
    names/values (Claude Code ignores it).
    """
    agent = await create_test_agent(client, "test-permission-allow-all-edits")
    session_id = await _create_session(client, agent["id"])
    # ``permission_mode: "default"`` (set by _claude_permission_payload)
    # is the mode that still prompts for edits, so the hint applies.
    payload = await _claude_permission_payload(tool_name="Edit")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # The UI hint is stamped only for edit tools — it drives the
    # "Accept & allow all edits" button.
    assert event["params"]["allow_all_edits"] is True

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"allow_all_edits": True},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # The setMode permission update is what actually switches the
    # session to acceptEdits. Shape matches the Agent SDK's
    # PermissionUpdate ``setMode`` variant; "session" scopes it to this
    # session so it resets on the next one.
    assert decision["updatedPermissions"] == [
        {"type": "setMode", "mode": "acceptEdits", "destination": "session"}
    ]


async def test_permission_request_hook_no_allow_all_edits_for_non_edit_tool(
    client: httpx.AsyncClient,
) -> None:
    """
    Non-edit tool (Bash): the endpoint does NOT stamp
    ``allow_all_edits``, and a plain accept produces a decision with
    no ``updatedPermissions``.

    Guards the user's core concern — the option must never surface
    where switching to ``acceptEdits`` would be a no-op (acceptEdits
    only auto-approves Edit/Write/MultiEdit/NotebookEdit, not Bash).
    """
    agent = await create_test_agent(client, "test-permission-no-edits-bash")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="Bash")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # No hint for Bash — the button is gated off client-side.
    assert "allow_all_edits" not in event["params"]

    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # A plain Approve must not mint a mode switch.
    assert "updatedPermissions" not in decision


async def test_permission_request_hook_spoofed_allow_all_edits_on_non_edit_tool_ignored(
    client: httpx.AsyncClient,
) -> None:
    """
    A client that sends ``content.allow_all_edits: true`` on a NON-edit
    tool (Bash) must NOT receive a ``setMode`` decision.

    The server re-derives eligibility from the gated tool/mode at the
    verdict site instead of trusting the client's content flag. Without
    that re-check, a crafted approval payload could flip the session
    into ``acceptEdits`` on a prompt the affordance was never offered
    for — the exact gating bypass this guards. (The UI never sends this;
    the test forges the payload directly.)
    """
    agent = await create_test_agent(client, "test-permission-spoofed-edits")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="Bash")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # Forge the flag the UI would never attach to a Bash prompt.
    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"allow_all_edits": True},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # Server ignores the spoofed flag — no mode switch for a non-edit tool.
    assert "updatedPermissions" not in decision


async def test_permission_request_hook_edit_plain_accept_has_no_mode_switch(
    client: httpx.AsyncClient,
) -> None:
    """
    Edit-tool prompt accepted via plain Approve (no
    ``allow_all_edits`` flag) → decision is a plain ``allow`` with no
    ``updatedPermissions``.

    Regression guard: the ``setMode`` update must be opt-in per click.
    If the endpoint emitted it for every edit-tool accept, clicking
    plain Approve would silently switch the whole session into
    auto-accept-edits — exactly the surprise this gating avoids.
    """
    agent = await create_test_agent(client, "test-permission-edit-plain")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="Write")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # The hint is present (Write is an edit tool)…
    assert event["params"]["allow_all_edits"] is True
    # …but a plain accept (no content flag) must not carry it through.
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    assert "updatedPermissions" not in decision


async def _claude_webfetch_payload(url: str = "https://github.com/cli/cli") -> dict[str, Any]:
    """
    Build a Claude PermissionRequest hook body for a WebFetch call.

    :param url: The URL WebFetch wants to fetch — its host scopes the
        persistent "don't ask again" rule.
    :returns: JSON-serializable PermissionRequest payload for WebFetch.
    """
    return {
        "session_id": "claude_sess_abc",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": "WebFetch",
        "tool_input": {"url": url, "prompt": "summarize"},
    }


async def test_permission_request_hook_remember_webfetch_domain_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    WebFetch prompt: the endpoint stamps a ``remember_scope`` carrying
    the request host, and resolving with ``content.remember`` makes the
    decision carry an ``addRules`` permission update that installs a
    session-scoped ``WebFetch(domain:<host>)`` allow rule.

    This restores native Claude Code parity: approving one github.com
    URL stops the per-call re-prompting for the whole domain. Failure
    modes this catches: the scope hint never gets stamped (no button);
    the verdict drops ``updatedPermissions`` (rule never installed, so
    same-domain calls keep prompting); the rule shape is wrong (Claude
    Code ignores it).
    """
    agent = await create_test_agent(client, "test-permission-remember-webfetch")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_webfetch_payload("https://github.com/cli/cli/issues/42")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # The scope hint drives the "don't ask again for github.com" button.
    assert event["params"]["remember_scope"] == {"tool": "WebFetch", "host": "github.com"}

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"remember": True},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # Shape matches the Agent SDK's PermissionUpdate ``addRules`` variant;
    # ``domain:`` scopes the rule to the host, "session" to this session.
    assert decision["updatedPermissions"] == [
        {
            "type": "addRules",
            "rules": [{"toolName": "WebFetch", "ruleContent": "domain:github.com"}],
            "behavior": "allow",
            "destination": "session",
        }
    ]


async def test_permission_request_hook_remember_tool_wide_fallback(
    client: httpx.AsyncClient,
) -> None:
    """
    Non-WebFetch tool (Bash): the ``remember_scope`` carries only the
    tool (no host), and accepting with ``content.remember`` installs a
    TOOL-WIDE allow rule — an ``addRules`` entry with ``toolName`` and
    no ``ruleContent``.

    Same fallback path a WebFetch with a missing/unparseable URL takes:
    when there's no domain to scope to, the rule covers the whole tool.
    """
    agent = await create_test_agent(client, "test-permission-remember-bash")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="Bash")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # Tool-wide scope: tool only, no host.
    assert event["params"]["remember_scope"] == {"tool": "Bash"}

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"remember": True},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # No ``ruleContent`` → the rule matches the whole tool.
    assert decision["updatedPermissions"] == [
        {
            "type": "addRules",
            "rules": [{"toolName": "Bash"}],
            "behavior": "allow",
            "destination": "session",
        }
    ]


async def test_permission_request_hook_remember_not_offered_for_edit_tool(
    client: httpx.AsyncClient,
) -> None:
    """
    Edit tools take the ``acceptEdits``/``setMode`` path, NOT a
    persistent allow rule, so the endpoint must not stamp
    ``remember_scope`` for them — and a forged ``content.remember`` on
    an edit-tool prompt must NOT produce an ``addRules`` decision.

    Server-side eligibility guard (mirrors the ``allow_all_edits``
    re-check): without it, a crafted approval payload could smuggle an
    allow rule onto a tool the affordance was never offered for.
    """
    agent = await create_test_agent(client, "test-permission-remember-edit-guard")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="Edit")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # No remember hint for edit tools (they get allow_all_edits instead).
    assert "remember_scope" not in event["params"]

    # Forge the flag the UI would never attach to an edit-tool prompt.
    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"remember": True},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # Server ignores the spoofed flag — no allow rule for an edit tool.
    # (No allow_all_edits flag was sent either, so no setMode update,
    # leaving the decision a plain allow with no permission updates.)
    assert "updatedPermissions" not in decision


async def test_permission_request_hook_webfetch_plain_accept_has_no_rule(
    client: httpx.AsyncClient,
) -> None:
    """
    WebFetch accepted via plain Approve (no ``remember`` flag) → a plain
    ``allow`` with no ``updatedPermissions``.

    Regression guard: the allow rule must be opt-in per click. A plain
    Approve must approve only THIS call, leaving future same-domain
    calls still prompting.
    """
    agent = await create_test_agent(client, "test-permission-webfetch-plain")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_webfetch_payload()

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # The hint is present (WebFetch is remember-eligible)…
    assert event["params"]["remember_scope"]["tool"] == "WebFetch"
    # …but a plain accept (no content flag) must not carry it through.
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    assert "updatedPermissions" not in decision


async def test_permission_request_hook_remember_webfetch_no_host_tool_wide(
    client: httpx.AsyncClient,
) -> None:
    """
    WebFetch whose URL has NO derivable host (a non-HTTP scheme) falls
    back to a TOOL-WIDE rule: the ``remember_scope`` carries the tool
    only (no ``host`` key), and accepting with ``content.remember``
    installs an ``addRules`` entry with ``toolName`` and no
    ``ruleContent``.

    Guards the WebFetch branch of the tool-wide fallback specifically:
    domain rules are HTTP(S)-oriented, so an ``ftp://`` URL can't be
    scoped to a domain — but the user can still stop the per-call
    prompting for WebFetch as a whole.
    """
    agent = await create_test_agent(client, "test-permission-remember-webfetch-toolwide")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_webfetch_payload("ftp://files.example.com/x")

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    # No host could be derived → tool-wide scope (tool only, no host).
    assert event["params"]["remember_scope"] == {"tool": "WebFetch"}

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"remember": True},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # No ``ruleContent`` → the rule matches every WebFetch call.
    assert decision["updatedPermissions"] == [
        {
            "type": "addRules",
            "rules": [{"toolName": "WebFetch"}],
            "behavior": "allow",
            "destination": "session",
        }
    ]


async def test_permission_request_hook_forwards_cwd_and_permission_mode(
    client: httpx.AsyncClient,
) -> None:
    """
    Claude's ``cwd`` and ``permission_mode`` make it onto the
    published elicitation request params as extras under MCP's
    ``extra="allow"`` policy.

    ``cwd`` rides along for UI cues like "Bash in /etc";
    ``permission_mode`` lets the UI badge the card with the mode
    Claude is in (``"default"`` / ``"acceptEdits"`` / ``"plan"``).

    Note: ``tool_use_id`` is intentionally absent — the fixtures omit
    it because Claude Code's PermissionRequest payload doesn't carry one
    (the id is only minted when the tool call is emitted, AFTER
    the permission check). With no id, the terminal-resolved fast path
    correlates a mirrored tool result to a parked prompt by exact
    ``(tool_name, tool_input)`` (see
    :func:`omnigent.server.routes.sessions._signal_terminal_resolved_harness_elicitation`),
    and the web UI clears a card strictly by ``elicitation_id`` on the
    server's ``response.elicitation_resolved`` event — never by a
    "first pending" heuristic.
    """
    agent = await create_test_agent(client, "test-permission-extras")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()
    payload["cwd"] = "/home/user/project"
    payload["permission_mode"] = "default"

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["cwd"] == "/home/user/project"
    assert params["permission_mode"] == "default"

    # Resolve so the hook task doesn't time out and stall pytest.
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text


async def test_permission_request_hook_surfaces_ask_user_question_structured(
    client: httpx.AsyncClient,
) -> None:
    """
    When the gated tool is AskUserQuestion, the endpoint stamps
    a structured ``ask_user_question`` payload onto the
    elicitation params (under MCP ``extra="allow"``) so the web
    UI can render an interactive form WITHOUT having to parse the
    truncated ``content_preview`` JSON string.

    Critical: ``content_preview`` is hard-capped at 1024 chars,
    which is enough for Bash/Edit but the AskUserQuestion payload
    blows past it (the live sample the user pasted truncated
    mid-string in the third question). Surfacing the full
    questions + options structurally is the only way to render
    the form reliably.
    """
    agent = await create_test_agent(client, "test-permission-aqu-structured")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="AskUserQuestion")
    payload["tool_input"] = {
        "questions": [
            {
                "question": "Which programming language?",
                "header": "Language",
                "options": [
                    {"label": "Python", "description": "Dynamic, ML-heavy"},
                    {"label": "Go", "description": "Static, fast"},
                    {"label": "Rust", "description": "Memory-safe"},
                ],
                "multiSelect": False,
            },
            {
                "question": "Which dev tools? (multi)",
                "header": "Tools",
                "options": [
                    {"label": "Claude Code"},
                    {"label": "VS Code"},
                ],
                "multiSelect": True,
            },
        ],
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert "ask_user_question" in params, params
    aqu = params["ask_user_question"]
    assert len(aqu["questions"]) == 2
    first = aqu["questions"][0]
    assert first["question"] == "Which programming language?"
    assert first["header"] == "Language"
    assert first["multiSelect"] is False
    assert first["options"][0] == {"label": "Python", "description": "Dynamic, ML-heavy"}
    second = aqu["questions"][1]
    assert second["multiSelect"] is True
    # Options without descriptions ride through with just the label.
    assert second["options"][0] == {"label": "Claude Code"}

    # Resolve through the supported session-scoped event route so the
    # hook task doesn't time out and stall pytest.
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text


async def test_permission_request_hook_substitutes_ask_user_question_answers(
    client: httpx.AsyncClient,
) -> None:
    """
    When the gated tool is AskUserQuestion and the user accepts
    with selections in ``content``, the hook's response decision
    carries ``updatedInput`` mirroring the original ``tool_input``
    plus an ``answers`` field populated from the verdict content.

    Without this, the form selection is recorded server-side but
    Claude never sees it — the LLM keeps blocking on the TUI
    picker even though the user already answered via the web UI.
    """
    agent = await create_test_agent(client, "test-permission-aqu-substitute")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="AskUserQuestion")
    payload["tool_input"] = {
        "questions": [
            {
                "question": "Which framework should we use?",
                "header": "Framework",
                "options": [
                    {"label": "React", "description": "JS UI library"},
                    {"label": "Vue", "description": "Progressive framework"},
                ],
                "multiSelect": False,
            },
            {
                "question": "Pick snacks",
                "header": "Snacks",
                "options": [
                    {"label": "Popcorn", "description": "Classic"},
                    {"label": "Pretzels", "description": "Salty"},
                ],
                "multiSelect": True,
            },
        ],
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "approval",
            "data": {
                "elicitation_id": event["elicitation_id"],
                "action": "accept",
                # Flat MCP ``ElicitResult.content`` shape — each question
                # text is one top-level field; single-select is a string,
                # multi-select is a ``list[str]``.
                "content": {
                    "Which framework should we use?": "Vue",
                    "Pick snacks": ["Popcorn", "Pretzels"],
                },
            },
        },
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    body = resp.json()
    decision = body["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    assert decision["updatedInput"]["questions"] == payload["tool_input"]["questions"]
    assert decision["updatedInput"]["answers"] == {
        "Which framework should we use?": "Vue",
        "Pick snacks": ["Popcorn", "Pretzels"],
    }


async def test_permission_request_hook_no_updated_input_without_answers(
    client: httpx.AsyncClient,
) -> None:
    """
    Approving an AskUserQuestion elicitation WITHOUT content (e.g.
    a bare ``{"action": "accept"}`` verdict) must NOT add an empty
    ``updatedInput`` to the decision — Claude would interpret that
    as "the user picked nothing" and the LLM would see an empty
    answer set. Bare-accept should fall through to the TUI picker.
    """
    agent = await create_test_agent(client, "test-permission-aqu-bare-accept")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="AskUserQuestion")
    payload["tool_input"] = {
        "questions": [
            {
                "question": "Q",
                "header": "H",
                "options": [{"label": "A", "description": "a"}],
                "multiSelect": False,
            },
        ],
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202
    resp = await hook_task
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision == {"behavior": "allow"}


async def test_permission_request_hook_surfaces_option_preview(
    client: httpx.AsyncClient,
) -> None:
    """
    When an AskUserQuestion option carries a ``preview`` field,
    the server's structured extraction surfaces it verbatim on
    the published elicitation params. Without this passthrough
    the UI can't render the <pre> preview block — the
    structured-extra helper was dropping ``preview`` even though
    Claude included it on the wire.
    """
    agent = await create_test_agent(client, "test-permission-aqu-preview")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="AskUserQuestion")
    payload["tool_input"] = {
        "questions": [
            {
                "question": "Which layout?",
                "header": "Layout",
                "options": [
                    {
                        "label": "Two-pane",
                        "description": "Side-by-side",
                        "preview": "[editor] | [output]",
                    },
                    {
                        "label": "Single",
                        "description": "One pane",
                        # No preview on this option — must NOT appear
                        # in the structured payload.
                    },
                ],
                "multiSelect": False,
            },
        ],
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    aqu = event["params"]["ask_user_question"]
    options = aqu["questions"][0]["options"]
    assert options[0]["preview"] == "[editor] | [output]"
    assert "preview" not in options[1]

    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202
    await hook_task


async def test_permission_request_hook_surfaces_exit_plan_mode_input(
    client: httpx.AsyncClient,
) -> None:
    """
    When the gated tool is ExitPlanMode, the endpoint stamps the
    FULL ``tool_input`` verbatim onto the elicitation params as an
    ``exit_plan_mode`` extra (under MCP ``extra="allow"``) so the
    web UI can render a dedicated plan-review card.

    Critical: ``content_preview`` is hard-capped at 1024 chars and
    real plans blow well past it — the structured extra is the only
    untruncated source. The input shape also varies across Claude
    Code builds (``plan`` markdown, ``allowedPrompts``, future
    fields), so the endpoint must pass every field through without
    filtering.
    """
    agent = await create_test_agent(client, "test-permission-epm-structured")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="ExitPlanMode")
    # ExitPlanMode fires while Claude is in plan mode.
    payload["permission_mode"] = "plan"
    # Plan markdown longer than the 1024-char content_preview cap —
    # proves the structured extra is NOT subject to the truncation.
    long_plan = "# Migration plan\n\n" + ("- step: do the thing\n" * 100)
    assert len(long_plan) > 1024
    payload["tool_input"] = {
        "plan": long_plan,
        # ``allowedPrompts`` is the newer-build field requesting
        # prompt-based permissions alongside the plan. An unknown
        # extra field rides along to prove no-filtering.
        "allowedPrompts": [
            {"tool": "Bash", "prompt": "run tests"},
            {"tool": "Bash", "prompt": "install dependencies"},
        ],
        "futureField": {"nested": True},
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    # The whole native tool_input — plan, allowedPrompts, and the
    # unknown field — must ride through verbatim. A missing key or a
    # truncated plan means the endpoint filtered/capped the extra.
    assert params["exit_plan_mode"] == payload["tool_input"], params
    # Plan cards are eligible for the "auto-accept edits" affordance
    # (Claude's native "Yes, and auto-accept edits" dialog option), so
    # the UI-button hint must be stamped alongside the plan.
    assert params["allow_all_edits"] is True

    # Resolve so the hook task doesn't time out and stall pytest.
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text
    # A plain accept ("Yes, manually approve edits") pins the session
    # to the prompting ``default`` mode rather than trusting whatever
    # mode Claude's plan-exit restores — every subsequent edit must
    # prompt. ``auto`` here would mean the auto-mode branch fired
    # without the allow_all_edits flag.
    assert resp.json()["hookSpecificOutput"]["decision"] == {
        "behavior": "allow",
        # ExitPlanMode is a requiresUserInteraction tool: Claude Code coerces a
        # bare allow back to an interactive prompt unless the decision echoes
        # ``updatedInput``. It mirrors the model's own tool_input (a no-op to
        # the plan), and its presence is what lets a web-UI approval exit plan
        # mode with no TUI keystroke.
        "updatedInput": payload["tool_input"],
        "updatedPermissions": [{"type": "setMode", "mode": "default", "destination": "session"}],
    }


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        (
            "Edit",
            {
                "file_path": "/tmp/cwd/app.py",
                "old_string": "x = 1\n" * 400,
                "new_string": "x = 2\n" * 400,
                "replace_all": False,
            },
        ),
        ("Write", {"file_path": "/tmp/cwd/notes.md", "content": "line\n" * 400}),
        (
            "MultiEdit",
            {
                "file_path": "/tmp/cwd/app.py",
                "edits": [{"old_string": "a", "new_string": "b"}],
            },
        ),
    ],
)
async def test_permission_request_hook_surfaces_file_edit_input(
    client: httpx.AsyncClient,
    tool_name: str,
    tool_input: dict[str, Any],
) -> None:
    """Edit-tool prompts carry the full tool call, live and through the approval link."""
    agent = await create_test_agent(client, "test-permission-file-edit")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name=tool_name)
    payload["tool_input"] = tool_input

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    file_edit = {"tool_name": tool_name, "tool_input": tool_input}
    assert params["file_edit"] == file_edit, params
    pending = await client.get(f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}")
    assert pending.status_code == 200, pending.text
    assert pending.json()["file_edit"] == file_edit

    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text


async def test_permission_request_hook_exit_plan_mode_auto_accept_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Accepting an ExitPlanMode prompt with ``allow_all_edits: true``
    in the verdict content returns ``behavior: allow`` PLUS a
    ``setMode → auto`` permission update — the plan card's "Yes, and
    use auto mode" option: exit plan mode and continue in Claude's
    ``auto`` mode (NOT the narrower ``acceptEdits`` the edit-tool
    affordance uses).

    Without the eligibility extension this verdict would come back
    as a plain allow and the user would be re-prompted for every
    edit the plan goes on to make.
    """
    agent = await create_test_agent(client, "test-permission-epm-auto-accept")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="ExitPlanMode")
    payload["permission_mode"] = "plan"
    payload["tool_input"] = {"plan": "# Plan\n\n- do the thing"}

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "approval",
            "data": {
                "elicitation_id": event["elicitation_id"],
                "action": "accept",
                # The UI's "auto-accept edits" button sends the same
                # flag the edit-tool affordance uses.
                "content": {"allow_all_edits": True},
            },
        },
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    # The setMode echo is what flips Claude into auto mode after it
    # exits plan mode; ``destination: session`` scopes it so the mode
    # resets on the next session rather than persisting to settings.
    # ``acceptEdits`` here would mean the edit-tool branch leaked onto
    # the plan path.
    assert decision["updatedPermissions"] == [
        {"type": "setMode", "mode": "auto", "destination": "session"}
    ]
    # updatedInput rides along on the auto path too — the requiresUserInteraction
    # escape hatch is mode-independent.
    assert decision["updatedInput"] == payload["tool_input"]


async def test_permission_request_hook_decline_forwards_feedback_message(
    client: httpx.AsyncClient,
) -> None:
    """
    Declining with ``content.feedback`` (the plan card's "Reject with
    feedback" flow) returns ``behavior: deny`` plus the feedback as
    ``decision.message`` — Claude Code surfaces it as the denial
    reason, so the model stays in plan mode and revises toward the
    feedback instead of guessing why the plan was refused.

    (The bare-decline shape — no ``message`` key — is covered by
    ``test_permission_request_hook_deny_round_trip``.)
    """
    agent = await create_test_agent(client, "test-permission-epm-feedback")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload(tool_name="ExitPlanMode")
    payload["permission_mode"] = "plan"
    payload["tool_input"] = {"plan": "# Plan\n\n- rewrite everything"}

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "approval",
            "data": {
                "elicitation_id": event["elicitation_id"],
                "action": "decline",
                "content": {"feedback": "Too risky — split it into two phases."},
            },
        },
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    # Feedback must ride through verbatim; a missing ``message`` means
    # the user's revision guidance never reached Claude.
    assert decision == {
        "behavior": "deny",
        "message": "Too risky — split it into two phases.",
    }


async def test_permission_request_hook_omits_structured_extras_for_other_tools(
    client: httpx.AsyncClient,
) -> None:
    """
    Tools other than AskUserQuestion / ExitPlanMode must NOT carry
    the ``ask_user_question`` / ``exit_plan_mode`` extras on their
    elicitation params. Without this guard the UI would attempt to
    render an interactive form (or a plan-review card) for a Bash
    permission prompt — wrong shape, wrong UX.
    """
    agent = await create_test_agent(client, "test-permission-aqu-absent")
    session_id = await _create_session(client, agent["id"])

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=await _claude_permission_payload(),  # default tool_name="Bash"
        )
    )

    event = await drain_task
    params = event["params"]
    assert "ask_user_question" not in params, params
    assert "exit_plan_mode" not in params, params
    assert "file_edit" not in params, params

    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202
    await hook_task


async def test_permission_request_hook_sends_a_long_calls_whole_input(
    client: httpx.AsyncClient,
) -> None:
    """
    A Claude shell prompt carries its whole input in ``tool_input``, however
    long, so a client can show a command longer than the 1024-character
    ``content_preview`` in full.
    """
    agent = await create_test_agent(client, "test-permission-whole-tool-input")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()
    payload["tool_input"] = {"command": "echo " + "x" * 20_000, "description": "Print a long line"}

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202
    await hook_task

    params = event["params"]
    assert payload["tool_input"]["command"] not in params["content_preview"]
    assert params["tool_input"] == payload["tool_input"], params


async def test_codex_command_approval_carries_a_long_commands_whole_call(
    client: httpx.AsyncClient,
) -> None:
    """
    A Codex command approval is published with its whole call in
    ``tool_input``, however long, and its verdict goes back to Codex.
    """
    agent = await create_test_agent(client, "test-codex-whole-tool-input")
    session_id = await _create_session(client, agent["id"])
    command = "echo " + "x" * 20_000
    payload = {
        "id": "req_command",
        "method": "item/commandExecution/requestApproval",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "call_123",
            "startedAtMs": 0,
            "command": command,
            "reason": "Print a long line",
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/codex-elicitation-request", json=payload)
    )

    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"decision": "accept"}
    params = event["params"]
    assert command not in params["content_preview"]
    assert params["tool_input"] == {
        "command": command,
        "kind": "command",
        "description": "Print a long line",
    }, params


async def test_permission_request_hook_timeout_returns_empty_body(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When no verdict arrives within the wait budget, the endpoint
    returns ``200`` with an empty body — Claude Code's HTTP hook
    contract treats that as "defer to the TUI prompt" (fail-ask).

    Without this contract: an unattended UI would block Claude's
    tool call for the full hook timeout (Claude's own default is
    ~10 minutes), then default to allow on its end. Returning empty
    early lets Claude fall back to its terminal prompt promptly.

    Asserts the response body is literally empty, not just empty
    JSON ``{}`` (the docs explicitly distinguish the two; only the
    empty-body form triggers TUI fallback cleanly).
    """
    monkeypatch.setattr(
        sessions_route,
        "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
        0.1,
    )
    agent = await create_test_agent(client, "test-permission-timeout")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert resp.status_code == 200, resp.text
    assert resp.content == b"", f"expected empty body on timeout, got {resp.content!r}"


async def test_permission_request_hook_timeout_clears_pending_index(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The pending-elicitations index is decremented when the hook
    times out — Claude's fail-ask fallback (user answers in the
    TUI instead of the web UI) is the ONLY signal the Omnigent server
    gets that the prompt is done.

    Without this, the sidebar badge stays stuck forever: the
    increment ran at SSE-publish time, but no
    ``approval`` POST ever arrives to clear it because the user
    answered out-of-band through Claude's TUI prompt.

    Asserts on the index state directly because the path the user
    reported is exactly "I answered in Claude, the badge never
    cleared" — i.e. the visible artifact is the index value
    flowing through ``GET /v1/sessions``.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    monkeypatch.setattr(
        sessions_route,
        "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
        0.1,
    )
    # Timeout defers the index clear by the re-park grace; shrink it
    # so the test observes the clear quickly.
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        0.05,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-permission-timeout-index")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    resolved_events: list[dict[str, object]] = []

    async def _drain_until_resolved() -> None:
        """
        Wait for the deferred ``response.elicitation_resolved`` publish.

        :returns: None.
        """
        async with asyncio.timeout(3.0):
            async for event in session_stream.subscribe(session_id):
                if event.get("type") == "response.elicitation_resolved":
                    resolved_events.append(event)
                    return

    drain_task = asyncio.create_task(_drain_until_resolved())
    # Give the subscriber a moment to register before the publisher
    # fires (publish is broadcast-to-current-subscribers).
    await asyncio.sleep(0.05)

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    # Sanity: the hook still returns the fail-ask shape (200 empty
    # body) so Claude proceeds to its TUI prompt. If this changes,
    # something else broke and the index assertion below is
    # secondary.
    assert resp.status_code == 200, resp.text
    assert resp.content == b"", f"expected empty body on timeout, got {resp.content!r}"
    # The deferred clear fires only after the re-park grace; waiting
    # for the resolved event (not sleeping) keeps this event-driven.
    await drain_task
    # Nobody answered, so the clear must say why there is no verdict; a
    # bare clear rendered as "Resolved elsewhere" and left the reporter's
    # session looking ambiguously stuck.
    assert resolved_events and resolved_events[0].get("reason") == "unanswered", resolved_events
    assert "action" not in resolved_events[0]
    # 0 = the deferred clear decremented the index even though no UI
    # verdict arrived. If > 0, the sidebar would show a stuck badge
    # for every claude-native session whose owner answered in the
    # TUI instead of the web UI.
    assert pending_elicitations.count_for(session_id) == 0, (
        f"index should clear after the hook timeout grace, got "
        f"{pending_elicitations.count_for(session_id)!r}. The bug "
        f"is in the hook wait's deferred-clear path: it must publish "
        f"response.elicitation_resolved when no re-park arrives."
    )
    pending_elicitations.reset_for_tests()


async def test_publish_elicitation_resolved_keeps_verdict_and_reason_exclusive(
    client: httpx.AsyncClient,
) -> None:
    """
    A verdict wins over a no-verdict reason; only a verdict-less clear carries one.

    The card reads ``reason`` only on the neutral pill, so a stray reason
    beside a real verdict would be ignored anyway; dropping it at the
    publisher keeps the wire contract self-enforcing for every consumer.
    """
    agent = await create_test_agent(client, "test-publish-resolved-exclusive")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, object]] = []

    async def _drain_three() -> None:
        """
        Collect the three resolved events published below.

        :returns: None.
        """
        async with asyncio.timeout(3.0):
            async for event in session_stream.subscribe(session_id):
                if event.get("type") == "response.elicitation_resolved":
                    captured.append(event)
                    if len(captured) == 3:
                        return

    drain_task = asyncio.create_task(_drain_three())
    await asyncio.sleep(0.05)
    sessions_route._publish_elicitation_resolved(
        session_id, "elicit_a", action="decline", reason="unanswered"
    )
    sessions_route._publish_elicitation_resolved(session_id, "elicit_b", reason="unanswered")
    sessions_route._publish_elicitation_resolved(session_id, "elicit_c", reason="because")
    await drain_task

    assert captured[0]["action"] == "decline"
    assert "reason" not in captured[0]
    assert "action" not in captured[1]
    assert captured[1]["reason"] == "unanswered"
    assert "action" not in captured[2]
    assert "reason" not in captured[2]


async def test_pre_resolved_elicitation_tombstone_expires_before_hook_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Expired pre-resolved tombstones are not consumed by later hooks.

    ``external_elicitation_resolved`` can race ahead of the Codex hook
    registration, but if the hook never arrives the tombstone must not
    live forever or resolve a much later prompt that reuses the same
    deterministic id.
    """
    # The server's effective retention must be the one the hook times against,
    # and outlast a silently dead poll's read timeout plus a reconnect.
    assert sessions_route._HARNESS_PRE_RESOLVED_ELICITATION_TTL_S == (
        PRE_RESOLVED_ELICITATION_TTL_S
    )
    assert sessions_route._HARNESS_PRE_RESOLVED_ELICITATION_TTL_S > HELD_POLL_READ_TIMEOUT_S + 30.0
    now = sessions_route.time.time()
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_PRE_RESOLVED_ELICITATION_TTL_S",
        10.0,
    )
    _harness_pre_resolved_elicitations.clear()
    try:
        _harness_pre_resolved_elicitations["elicit_expired"] = _PreResolvedHarnessElicitation(
            session_id="conv_123",
            created_at=now - 11.0,
        )

        assert not sessions_route._consume_pre_resolved_harness_elicitation(
            "conv_123",
            "elicit_expired",
        )
        assert _harness_pre_resolved_elicitations.all_values() == []
    finally:
        _harness_pre_resolved_elicitations.clear()


async def test_pre_resolved_elicitation_tombstones_prune_expired_and_excess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Pre-resolved tombstones are bounded even when no hook arrives.

    The old map accepted arbitrary ``external_elicitation_resolved``
    ids for valid sessions and never reaped them. Inserting a new
    tombstone now prunes expired entries and drops the oldest live
    entries beyond the configured cap.
    """
    now = sessions_route.time.time()
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_PRE_RESOLVED_ELICITATION_TTL_S",
        10.0,
    )
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_PRE_RESOLVED_ELICITATION_MAX_ENTRIES",
        2,
    )
    _harness_pre_resolved_elicitations.clear()
    try:
        _harness_pre_resolved_elicitations.update(
            {
                "elicit_expired": _PreResolvedHarnessElicitation(
                    session_id="conv_123",
                    created_at=now - 11.0,
                ),
                "elicit_oldest_live": _PreResolvedHarnessElicitation(
                    session_id="conv_123",
                    created_at=now - 3.0,
                ),
                "elicit_newer_live": _PreResolvedHarnessElicitation(
                    session_id="conv_123",
                    created_at=now - 2.0,
                ),
            }
        )

        sessions_route._signal_harness_elicitation_resolved_by_id(
            "conv_123",
            "elicit_newest_live",
        )

        assert set(_harness_pre_resolved_elicitations) == {
            "elicit_newer_live",
            "elicit_newest_live",
        }
    finally:
        _harness_pre_resolved_elicitations.clear()


async def test_permission_request_hook_clears_index_on_client_disconnect(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When the upstream client (Claude) closes its HTTP connection
    mid-park, the hook returns the fail-ask shape promptly — without
    waiting the full timeout — and the elicitation drops from the
    pending index after the re-park grace elapses with no retry.

    A severed connection is ambiguous (TUI answered vs proxy cut an
    idle long-poll), so the clear waits out the grace instead of
    wiping a card the hook's retry is about to re-park.

    The disconnect is simulated by patching the polling helper rather
    than wiring a real TCP teardown through the in-process ASGI
    transport — deterministic, no transport-layer timing dependence.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    async def _disconnect_immediately(_request: Any) -> None:
        # One short yield so the future-watcher in the asyncio.wait
        # set sees the disconnect task complete after the hook has
        # published the SSE event — same ordering the real socket
        # close would produce.
        await asyncio.sleep(0.01)

    monkeypatch.setattr(
        sessions_route,
        "_poll_request_disconnect",
        _disconnect_immediately,
    )
    # Pin the timeout high so the test fails fast if the disconnect
    # race regresses — without the patch the hook would park here
    # for 300s rather than returning on the disconnect signal.
    monkeypatch.setattr(
        sessions_route,
        "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
        30.0,
    )
    # Wide enough that the count==1 assertion can't race the deferred
    # clear (only a sub-ms in-process round-trip happens in between).
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        1.0,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-permission-disconnect")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    async def _drain_until_resolved() -> None:
        """
        Wait for the deferred ``response.elicitation_resolved`` publish.

        :returns: None.
        """
        async with asyncio.timeout(3.0):
            async for event in session_stream.subscribe(session_id):
                if event.get("type") == "response.elicitation_resolved":
                    return

    drain_task = asyncio.create_task(_drain_until_resolved())
    await asyncio.sleep(0.05)

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    # Fail-ask shape: 200 with empty body so Claude falls through to
    # its TUI prompt. Asserting both fields because returning 200 +
    # decision JSON would tell Claude to honor a verdict that never
    # arrived.
    assert resp.status_code == 200, resp.text
    assert resp.content == b"", f"expected empty body on disconnect, got {resp.content!r}"
    # 1 = the disconnect did NOT clear the index synchronously — the
    # prompt stays visible through the grace so a hook retry can
    # re-park it. 0 here would mean the deferred clear regressed to
    # the old immediate wipe (blocked sub-agents go invisible again).
    assert pending_elicitations.count_for(session_id) == 1, (
        f"index should survive the disconnect until the grace elapses, "
        f"got {pending_elicitations.count_for(session_id)!r}"
    )
    # After the grace passes with no re-park, the deferred clear must
    # fire so badges don't stick when the hook died for real.
    await drain_task
    assert pending_elicitations.count_for(session_id) == 0, (
        f"index should clear after the un-re-parked grace, got "
        f"{pending_elicitations.count_for(session_id)!r}"
    )
    pending_elicitations.reset_for_tests()


_REATTACH_ELICITATION_ID = f"elicit_claude_{'ab' * 16}"
_GAP_TWIN_ELICITATION_ID = f"elicit_claude_{'cd' * 16}"
_LIVE_ANSWERED_ELICITATION_ID = f"elicit_claude_{'ef' * 16}"
_LIVE_TWIN_ELICITATION_ID = f"elicit_claude_{'12' * 16}"


async def test_permission_hook_repark_within_grace_keeps_card_pending(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A hook retry that re-parks the same ``_omnigent_elicitation_id``
    within the grace keeps the approval card pending and receives the
    eventual web verdict.

    This is the proxy-cut path that left headless sub-agents invisibly
    blocked: the old code cleared the card the moment the long-poll was
    severed, while the prompt lived on in an unattended tmux pane.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    disconnect_calls = 0

    async def _disconnect_first_call_only(_request: Any) -> None:
        """
        Sever the first hook long-poll; park every later one.

        :param _request: Ignored FastAPI request.
        :returns: None when simulating the first call's disconnect.
        """
        nonlocal disconnect_calls
        disconnect_calls += 1
        if disconnect_calls == 1:
            # Yield once so the disconnect lands after the hook
            # published its SSE event, like a real socket close.
            await asyncio.sleep(0.01)
            return
        # Later calls (the re-park) stay connected; the asyncio.wait
        # race cancels this when a verdict arrives.
        await asyncio.Event().wait()

    monkeypatch.setattr(
        sessions_route,
        "_poll_request_disconnect",
        _disconnect_first_call_only,
    )
    # Wide enough that the re-park always lands before the grace expires.
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        1.0,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-permission-repark")
    session_id = await _create_session(client, agent["id"])
    payload = {
        **(await _claude_permission_payload()),
        "_omnigent_elicitation_id": _REATTACH_ELICITATION_ID,
    }

    resolved_events: list[dict[str, Any]] = []

    async def _capture_resolved() -> None:
        """
        Record every resolved event for this session until cancelled.

        :returns: None.
        """
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_resolved":
                resolved_events.append(event)

    capture_task = asyncio.create_task(_capture_resolved())
    await asyncio.sleep(0.05)

    # First long-poll: severed by the disconnect fake → fail-ask.
    first = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert first.status_code == 200, first.text
    assert first.content == b"", f"severed poll should fail-ask, got {first.content!r}"
    # Grab the severed wait's deferred clear so we can await it, not sleep.
    deferred_tasks = set(sessions_route._deferred_elicitation_clear_tasks)
    assert len(deferred_tasks) == 1, (
        f"expected one deferred clear after the severed poll, got "
        f"{len(deferred_tasks)} — disconnect regressed to immediate wipe, or leaked tasks."
    )

    # Retry re-parks the SAME id while the grace is still running.
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )
    # The re-park republishes the request; wait for it so the verdict
    # below cannot race the registration.
    event = await _drain_until_elicitation(session_id)
    assert event["elicitation_id"] == _REATTACH_ELICITATION_ID

    # Run the deferred clear to completion: it must see the re-park and no-op.
    for task in deferred_tasks:
        await asyncio.wait_for(task, timeout=5.0)
    # 1 = the card survived the severed long-poll because the retry
    # re-parked inside the grace. 0 = the deferred clear ignored the
    # re-park and wiped the live prompt (the production bug).
    assert pending_elicitations.count_for(session_id) == 1, (
        f"re-parked elicitation should stay pending, got "
        f"{pending_elicitations.count_for(session_id)!r}"
    )
    assert resolved_events == [], (
        f"no resolved event may be published while the prompt is "
        f"re-parked, got {resolved_events!r}"
    )

    verdict = await _post_approval(client, session_id, _REATTACH_ELICITATION_ID, "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text
    # The retried poll (not the severed one) carries the verdict.
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    capture_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await capture_task
    pending_elicitations.reset_for_tests()


async def test_permission_hook_verdict_during_gap_honored_on_repark(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    held_repark_grace: asyncio.Event,
) -> None:
    """
    A web verdict that lands between a severed long-poll and its retry
    is handed to the retry via the pre-resolved tombstone.

    Without it the retry would re-publish and fail-ask later — the
    user's click silently dropped, the sub-agent still blocked. The
    identical twin parked afterwards must not be settled by the answered
    question's late tool result: the retry that recovered the verdict
    has to record its web-answer credit.
    """
    from omnigent.runtime import pending_elicitations

    disconnect_calls = 0

    async def _sever_first_poll_only(_request: Any) -> None:
        """
        Sever the first hook long-poll; keep every later one connected.

        :param _request: Ignored FastAPI request.
        :returns: None for the first poll; blocks forever for later polls.
        """
        nonlocal disconnect_calls
        disconnect_calls += 1
        if disconnect_calls == 1:
            return
        await asyncio.Event().wait()

    monkeypatch.setattr(
        sessions_route,
        "_poll_request_disconnect",
        _sever_first_poll_only,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-permission-gap-verdict")
    session_id = await _create_session(client, agent["id"])
    payload = {
        **(await _claude_permission_payload("AskUserQuestion")),
        "tool_input": _IDENTICAL_QUESTION,
        "_omnigent_elicitation_id": _REATTACH_ELICITATION_ID,
    }
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- subscriber registers

    first = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert first.status_code == 200, first.text
    assert first.content == b""
    await asyncio.wait_for(held_repark_grace.wait(), timeout=budget(5.0))
    assert pending_elicitations.count_for(session_id) == 1
    assert _REATTACH_ELICITATION_ID not in sessions_route._harness_elicitation_registry

    # Verdict arrives while NO wait is parked (the gap).
    verdict = await _post_approval(client, session_id, _REATTACH_ELICITATION_ID, "accept")
    assert verdict.status_code == 202, verdict.text
    # The approval cleared the index even though nothing was parked.
    assert pending_elicitations.count_for(session_id) == 0

    # The retry consumes the tombstone and returns the verdict without
    # re-publishing the prompt (it would otherwise park again and the
    # disconnect fake would fail-ask it).
    second = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert second.status_code == 200, second.text
    body = second.json()
    # "allow" proves the gap verdict was honored; an empty body here
    # would mean the tombstone was dropped and the click lost.
    assert body["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    # The identical question is asked again and parks before Claude's call
    # for the answered one is mirrored.
    hook_twin = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json={**payload, "_omnigent_elicitation_id": _GAP_TWIN_ELICITATION_ID},
        )
    )
    await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_request"
            and e.get("elicitation_id") == _GAP_TWIN_ELICITATION_ID
        ),
    )
    answered_call = {
        "agent": "Claude",
        "name": "AskUserQuestion",
        "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
        "call_id": "toolu_question_gap",
    }
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        answered_call,
        source_id="src_fc_gap",
        response_id="resp_gap",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_gap", "output": "answered"},
        source_id="src_fco_gap",
        response_id="resp_gap",
    )
    # The twin must stay parked through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook_twin.done(), "the answered question's late result settled its identical twin"
    assert not [
        e
        for e in captured
        if e.get("type") == "response.elicitation_resolved"
        and e.get("elicitation_id") == _GAP_TWIN_ELICITATION_ID
    ]

    verdict = await _post_approval(client, session_id, _GAP_TWIN_ELICITATION_ID, "accept")
    assert verdict.status_code == 202, verdict.text
    twin = await asyncio.wait_for(hook_twin, timeout=budget(5.0))
    assert twin.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert twin.headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") is None
    capture_task.cancel()
    pending_elicitations.reset_for_tests()


async def test_live_verdict_then_tombstone_retry_credits_its_result_once(
    client: httpx.AsyncClient,
) -> None:
    """
    A verdict its live waiter already credited earns no second credit on retry.

    The answered waiter is still parked when the web verdict lands, so it
    records the web-answer credit itself. Its retry then returns the verdict
    from the tombstone. A second credit would absorb a later identical result
    that must settle the still-parked twin.
    """
    agent = await create_test_agent(client, "test-live-verdict-single-credit")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- subscriber registers
    payload = {
        **await _claude_permission_payload("AskUserQuestion"),
        "tool_input": _IDENTICAL_QUESTION,
        "_omnigent_elicitation_id": _LIVE_ANSWERED_ELICITATION_ID,
    }
    hook_answered = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_request"
            and e.get("elicitation_id") == _LIVE_ANSWERED_ELICITATION_ID
        ),
    )
    hook_twin = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json={**payload, "_omnigent_elicitation_id": _LIVE_TWIN_ELICITATION_ID},
        )
    )
    await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_request"
            and e.get("elicitation_id") == _LIVE_TWIN_ELICITATION_ID
        ),
    )

    verdict = await _post_approval(client, session_id, _LIVE_ANSWERED_ELICITATION_ID, "accept")
    assert verdict.status_code == 202, verdict.text
    answered = await asyncio.wait_for(hook_answered, timeout=budget(5.0))
    assert answered.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    # Claude's hook retries the answered prompt; the tombstone returns its verdict again.
    retried = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    # The answered question's own call and result spend its one credit.
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {
            "agent": "Claude",
            "name": "AskUserQuestion",
            "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
            "call_id": "toolu_question_live_answered",
        },
        source_id="src_fc_live_answered",
        response_id="resp_live_answered",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_live_answered", "output": "answered"},
        source_id="src_fco_live_answered",
        response_id="resp_live_answered",
    )
    # The twin must stay parked through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook_twin.done(), "the answered question's result settled its identical twin"

    # A terminal answer to a later identical question must still settle the twin.
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {
            "agent": "Claude",
            "name": "AskUserQuestion",
            "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
            "call_id": "toolu_question_terminal",
        },
        source_id="src_fc_terminal",
        response_id="resp_terminal",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_terminal", "output": "answered"},
        source_id="src_fco_terminal",
        response_id="resp_terminal",
    )
    done, _pending = await asyncio.wait({hook_twin}, timeout=budget(5.0))
    if hook_twin not in done:
        hook_twin.cancel()
        raise AssertionError("a leftover credit absorbed the terminal answer for the twin")
    twin = hook_twin.result()
    assert twin.headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") == "1"
    capture_task.cancel()


async def test_permission_hook_rejects_malformed_reattach_id(
    client: httpx.AsyncClient,
) -> None:
    """
    A client-supplied ``_omnigent_elicitation_id`` outside the
    claude-hook namespace is rejected at the route boundary.

    The id is client-controlled; without the format gate a client
    could squat on Codex deterministic ids or server-minted ids and
    interfere with another prompt's lifecycle.
    """
    agent = await create_test_agent(client, "test-permission-bad-id")
    session_id = await _create_session(client, agent["id"])
    payload = {
        **(await _claude_permission_payload()),
        "_omnigent_elicitation_id": "elicit_codex_squat",
    }

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert resp.status_code == 400, resp.text
    assert "_omnigent_elicitation_id" in resp.text


async def test_permission_hook_rejects_reattach_id_owned_by_other_session(
    client: httpx.AsyncClient,
) -> None:
    """
    A re-attach id currently parked by another session is rejected.

    Cross-session guard: session B must not be able to adopt session
    A's live elicitation id — doing so would overwrite A's owner
    registration and let B's approval flow resolve A's prompt.
    """
    agent = await create_test_agent(client, "test-permission-id-collision")
    session_a = await _create_session(client, agent["id"])
    session_b = await _create_session(client, agent["id"])
    payload = {
        **(await _claude_permission_payload()),
        "_omnigent_elicitation_id": _REATTACH_ELICITATION_ID,
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_a))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_a}/hooks/permission-request",
            json=payload,
        )
    )
    event = await drain_task
    assert event["elicitation_id"] == _REATTACH_ELICITATION_ID

    # Session B tries to park the id session A currently owns.
    resp = await client.post(
        f"/v1/sessions/{session_b}/hooks/permission-request",
        json=payload,
    )
    assert resp.status_code == 400, resp.text
    assert "different session" in resp.text

    # Unwind session A's parked hook so no task leaks past the test.
    verdict = await _post_approval(client, session_a, _REATTACH_ELICITATION_ID, "decline")
    assert verdict.status_code == 202, verdict.text
    resp_a = await hook_task
    assert resp_a.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"


async def test_codex_mcp_elicitation_hook_accept_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Codex ``mcpServer/elicitation/request`` frames are published to the
    web UI and the accepted form content is returned in Codex's
    app-server result shape.

    This is the native-Codex equivalent of the Claude permission hook
    allow path: a forwarded app-server request parks on the shared
    elicitation registry, the web ``approval`` event resolves it, and
    the hook response is exactly what the forwarder sends back over
    JSON-RPC.
    """
    agent = await create_test_agent(client, "test-codex-mcp-elicit")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": 7,
        "method": "mcpServer/elicitation/request",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "serverName": "booking",
            "mode": "form",
            "message": "Pick a date",
            "requestedSchema": {
                "type": "object",
                "properties": {"date": {"type": "string"}},
            },
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["message"] == "Pick a date"
    assert params["requestedSchema"] == payload["params"]["requestedSchema"]
    assert params["server_name"] == "booking"
    assert params["codex_method"] == "mcpServer/elicitation/request"
    assert params["codex_request_id"] == 7

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"date": "tomorrow"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "action": "accept",
        "content": {"date": "tomorrow"},
        "_meta": None,
    }


async def test_codex_mcp_elicitation_hook_persists_web_session_approval(
    client: httpx.AsyncClient,
) -> None:
    """Web can return a Codex-advertised session persistence choice."""
    agent = await create_test_agent(client, "test-codex-mcp-persist-session")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": 8,
        "method": "mcpServer/elicitation/request",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "serverName": "omnigent",
            "mode": "form",
            "message": 'Allow the omnigent MCP server to run tool "sys_read_inbox"?',
            "requestedSchema": {"type": "object", "properties": {}},
            "_meta": {
                "codex_approval_kind": "mcp_tool_call",
                "persist": ["session", "always"],
            },
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    assert event["params"]["_meta"] == payload["params"]["_meta"]
    verdict = await client.post(
        f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}/resolve",
        json={"action": "accept", "_meta": {"persist": "session"}},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "action": "accept",
        "content": None,
        "_meta": {"persist": "session"},
    }


async def test_codex_pending_elicitation_survives_session_snapshot_refresh(
    client: httpx.AsyncClient,
) -> None:
    """
    A parked Codex app-server elicitation is replayed by session snapshot.

    This exercises the real hook path instead of seeding
    ``pending_elicitations`` directly: the Codex request parks in the
    shared harness elicitation registry, publishes
    ``response.elicitation_request``, and ``GET /v1/sessions/{id}``
    must include that exact event in ``pending_elicitations`` so a
    browser refresh can reconstruct the approval card.

    :param client: Test HTTP client.
    :returns: None.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-codex-pending-refresh")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": 17,
        "method": "item/commandExecution/requestApproval",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_cmd",
            "startedAtMs": 1,
            "approvalId": None,
            "reason": "test command approval",
            "command": "date",
            "cwd": "/tmp/workspace",
            "commandActions": [],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    elicitation_id = event["elicitation_id"]
    assert pending_elicitations.count_for(session_id) == 1

    snapshot_resp = await client.get(f"/v1/sessions/{session_id}")
    assert snapshot_resp.status_code == 200, snapshot_resp.text
    pending_payloads = snapshot_resp.json()["pending_elicitations"]
    assert len(pending_payloads) == 1
    replay = pending_payloads[0]
    assert replay["type"] == "response.elicitation_request"
    assert replay["elicitation_id"] == elicitation_id
    assert replay["params"]["command"] == "date"
    assert replay["params"]["cwd"] == "/tmp/workspace"

    verdict = await _post_approval(client, session_id, elicitation_id, "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"decision": "accept"}
    pending_elicitations.reset_for_tests()


async def test_codex_elicitation_resolved_event_clears_hook_wait(
    client: httpx.AsyncClient,
) -> None:
    """
    Codex ``serverRequest/resolved`` propagation clears the web prompt.

    The Codex-native forwarder posts ``external_elicitation_resolved``
    when another Codex client answers the JSON-RPC request first. The
    server must resolve the parked hook wait and publish the standard
    ``response.elicitation_resolved`` SSE event for the deterministic
    Omnigent elicitation id.
    """
    agent = await create_test_agent(client, "test-codex-resolved-event")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": 7,
        "method": "mcpServer/elicitation/request",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "serverName": "booking",
            "mode": "form",
            "message": "Pick a date",
            "requestedSchema": {
                "type": "object",
                "properties": {"date": {"type": "string"}},
            },
        },
    }
    expected_elicitation_id = codex_elicitation_id(
        session_id,
        "mcpServer/elicitation/request",
        7,
    )
    request_seen = asyncio.Event()
    captured: list[dict[str, Any]] = []

    async def _capture() -> None:
        """
        Capture the request and resolved stream events for this hook.

        :returns: None after the resolved event is observed.
        """
        async with asyncio.timeout(5.0):
            async for event in session_stream.subscribe(session_id):
                if event.get("type") in {
                    "response.elicitation_request",
                    "response.elicitation_resolved",
                }:
                    captured.append(event)
                if event.get("type") == "response.elicitation_request":
                    request_seen.set()
                if event.get("type") == "response.elicitation_resolved":
                    return

    capture_task = asyncio.create_task(_capture())
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )
    await asyncio.wait_for(request_seen.wait(), timeout=5.0)

    request_event = next(e for e in captured if e.get("type") == "response.elicitation_request")
    assert request_event["elicitation_id"] == expected_elicitation_id

    resolved_resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_elicitation_resolved",
            "data": {"elicitation_id": expected_elicitation_id},
        },
    )
    assert resolved_resp.status_code == 202, resolved_resp.text

    hook_resp = await hook_task
    assert hook_resp.status_code == 200, hook_resp.text
    assert hook_resp.text == ""
    await capture_task

    resolved = [e for e in captured if e.get("type") == "response.elicitation_resolved"]
    assert len(resolved) == 1
    assert resolved[0]["elicitation_id"] == expected_elicitation_id


async def test_codex_request_user_input_hook_returns_id_keyed_answers(
    client: httpx.AsyncClient,
) -> None:
    """
    Codex ``item/tool/requestUserInput`` frames use the shared
    AskUserQuestion form payload, but return answers keyed by Codex's
    stable question id rather than by display text.

    Without this id preservation the web UI can render the question,
    but the app-server receives an empty ``answers`` object and Codex
    keeps waiting for input.
    """
    agent = await create_test_agent(client, "test-codex-request-user-input")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": "req_9",
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_123",
            "questions": [
                {
                    "id": "framework",
                    "header": "Framework",
                    "question": "Which framework?",
                    "options": [{"label": "React", "description": "JS UI"}],
                    "isOther": False,
                    "isSecret": False,
                }
            ],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    ask_payload = event["params"]["ask_user_question"]
    assert ask_payload["questions"][0]["id"] == "framework"
    assert ask_payload["questions"][0]["question"] == "Which framework?"
    assert ask_payload["questions"][0]["options"] == [{"label": "React", "description": "JS UI"}]

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"framework": "React"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"answers": {"framework": {"answers": ["React"]}}}


@pytest.mark.parametrize(
    ("is_blocking", "expected_forwards"),
    [(None, [{"type": "interrupt"}]), (True, [{"type": "interrupt"}]), (False, [])],
    ids=["unspecified", "blocking", "non_blocking"],
)
async def test_codex_request_user_input_decline_interrupts_only_blocking_questions(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    is_blocking: bool | None,
    expected_forwards: list[dict[str, Any]],
) -> None:
    """
    Declining a blocking Codex question interrupts its turn; a non-blocking one does not.

    An async question card has no Codex turn waiting on it, so dismissing it
    must not stop the work Codex continued with, and its card must not lock
    the web composer.
    """
    forwarded: list[dict[str, Any]] = []

    async def record_forward(
        _session_id: str, _router: object, event: dict[str, Any], **_kwargs: object
    ) -> None:
        forwarded.append(event)

    monkeypatch.setattr(sessions_route, "_forward_session_change_to_runner", record_forward)
    agent = await create_test_agent(client, "test-codex-question-decline")
    session_id = await _create_session(client, agent["id"])
    params: dict[str, Any] = {
        "threadId": "thread_123",
        "turnId": "turn_123",
        "itemId": "call_123",
        "questions": [
            {
                "id": "0",
                "question": "Which option do you want?",
                "options": [{"label": "Alpha"}, {"label": "Beta"}],
                "isOther": True,
                "isSecret": False,
            }
        ],
    }
    if is_blocking is not None:
        params["isBlocking"] = is_blocking
    payload = {"id": "req_question", "method": "item/tool/requestUserInput", "params": params}

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "decline")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"answers": {}}
    assert forwarded == expected_forwards
    assert event["params"].get("is_blocking", "unset") == (
        False if is_blocking is False else "unset"
    )


async def test_codex_plan_mode_final_prompt_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Codex plan mode's final "Implement this plan?" prompt is surfaced
    as a structured web approval form and returns the selected option
    under the stable question id.
    """
    agent = await create_test_agent(client, "test-codex-plan-final-prompt")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": "plan_prompt",
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_plan_prompt",
            "questions": [
                {
                    "id": "plan_decision",
                    "header": "Plan",
                    "question": "Implement this plan?",
                    "options": [
                        {
                            "label": "Yes, implement this plan",
                            "description": "Switch to Default and start coding.",
                        },
                        {
                            "label": "Yes, clear context and implement",
                            "description": "Fresh thread. Context: 8% used.",
                        },
                        {
                            "label": "No, stay in Plan mode",
                            "description": "Continue planning with the model.",
                        },
                    ],
                    "isOther": False,
                    "isSecret": False,
                }
            ],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["message"] == "Codex needs input"
    question = params["ask_user_question"]["questions"][0]
    assert question["id"] == "plan_decision"
    assert question["question"] == "Implement this plan?"
    assert [option["label"] for option in question["options"]] == [
        "Yes, implement this plan",
        "Yes, clear context and implement",
        "No, stay in Plan mode",
    ]

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"plan_decision": "Yes, implement this plan"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"answers": {"plan_decision": {"answers": ["Yes, implement this plan"]}}}


async def test_codex_command_approval_hook_accept_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Codex command approval requests are published as binary web
    approvals and accepted web verdicts return Codex's command
    approval response shape.
    """
    agent = await create_test_agent(
        client,
        "test-codex-command-approval",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": 13,
        "method": "item/commandExecution/requestApproval",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_cmd",
            "startedAtMs": 1,
            "approvalId": None,
            "reason": "test command approval",
            "command": "date",
            "cwd": "/tmp/workspace",
            "commandActions": [],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["message"] == "Codex wants to run **date**"
    assert params["command"] == "date"
    assert params["cwd"] == "/tmp/workspace"
    assert params["reason"] == "test command approval"
    assert params["codex_method"] == "item/commandExecution/requestApproval"

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"decision": "accept"}


async def test_codex_command_approval_hook_remembers_offered_rule(
    client: httpx.AsyncClient,
) -> None:
    """
    A remember choice bound to the displayed request fingerprint
    returns Codex's offered ``acceptWithExecpolicyAmendment`` decision.
    """
    agent = await create_test_agent(client, "test-codex-execpolicy-approval")
    session_id = await _create_session(client, agent["id"])
    amendment = [".venv/bin/python", "-m", "pytest"]
    payload = {
        "id": 131,
        "method": "item/commandExecution/requestApproval",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_cmd",
            "startedAtMs": 1,
            "approvalId": None,
            "reason": "test command approval",
            "command": (".venv/bin/python -m pytest tests/harnesses/codex_native/session/ -q"),
            "cwd": "/tmp/workspace",
            "commandActions": [],
            "availableDecisions": [
                "accept",
                {
                    "acceptWithExecpolicyAmendment": {
                        "execpolicy_amendment": amendment,
                    },
                },
                "cancel",
            ],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["execpolicy_amendment"] == amendment

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={
            "remember": True,
            "request_fingerprint": params["approval_request_fingerprint"],
        },
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "decision": {
            "acceptWithExecpolicyAmendment": {
                "execpolicy_amendment": amendment,
            },
        },
    }


async def test_codex_command_approval_hook_rejects_client_supplied_execpolicy_amendment(
    client: httpx.AsyncClient,
) -> None:
    """
    A verdict that supplies its own execpolicy amendment fails instead
    of degrading to a plain command accept.
    """
    agent = await create_test_agent(client, "test-codex-execpolicy-invalid")
    session_id = await _create_session(client, agent["id"])
    amendment = [".venv/bin/python", "-m", "pytest"]
    payload = {
        "id": 132,
        "method": "item/commandExecution/requestApproval",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_cmd",
            "startedAtMs": 1,
            "approvalId": None,
            "reason": "test command approval",
            "command": (".venv/bin/python -m pytest tests/harnesses/codex_native/session/ -q"),
            "cwd": "/tmp/workspace",
            "commandActions": [],
            "availableDecisions": [
                "accept",
                {
                    "acceptWithExecpolicyAmendment": {
                        "execpolicy_amendment": amendment,
                    },
                },
                "cancel",
            ],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"execpolicy_amendment": []},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "invalid_input"
    assert "cannot supply its own execpolicy amendment" in resp.json()["error"]["message"]


async def test_codex_permissions_approval_hook_grants_requested_profile(
    client: httpx.AsyncClient,
) -> None:
    """
    Codex ``item/permissions/requestApproval`` frames are surfaced as
    web approvals and accepted verdicts return the requested permission
    profile in Codex's response shape.
    """
    agent = await create_test_agent(client, "test-codex-permissions-approval")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": 14,
        "method": "item/permissions/requestApproval",
        "params": {
            "threadId": "thread_123",
            "turnId": "turn_123",
            "itemId": "item_permissions",
            "startedAtMs": 1,
            "cwd": "/tmp/workspace",
            "reason": "need network",
            "permissions": {
                "network": {"enabled": True},
                "fileSystem": None,
            },
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["message"] == "Codex requests additional permissions"
    assert params["cwd"] == "/tmp/workspace"
    assert params["reason"] == "need network"
    assert params["permissions"] == payload["params"]["permissions"]
    assert params["codex_method"] == "item/permissions/requestApproval"

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "permissions": {"network": {"enabled": True}},
        "scope": "turn",
    }


async def test_codex_legacy_exec_command_approval_uses_legacy_decision_literals(
    client: httpx.AsyncClient,
) -> None:
    """
    Older Codex ``execCommandApproval`` requests expect
    ``approved``/``denied`` review decisions rather than v2
    ``accept``/``decline`` literals.
    """
    agent = await create_test_agent(client, "test-codex-legacy-command-approval")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "id": "legacy_1",
        "method": "execCommandApproval",
        "params": {
            "conversationId": "thread_123",
            "callId": "call_123",
            "approvalId": None,
            "command": ["date"],
            "cwd": "/tmp/workspace",
            "reason": "test legacy approval",
            "parsedCmd": [],
        },
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=payload,
        )
    )

    event = await drain_task
    params = event["params"]
    assert params["command"] == "date"
    assert params["call_id"] == "call_123"

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "decline",
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"decision": "denied"}


async def test_codex_elicitation_hook_timeout_clears_pending_index(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Codex-native elicitation timeout uses the same cleanup path as the
    Claude hook: return an empty body and decrement the pending
    elicitation index once the re-park grace elapses with no retry.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    monkeypatch.setattr(
        sessions_route,
        "_CODEX_NATIVE_ELICITATION_HOOK_TIMEOUT_S",
        0.1,
    )
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        0.05,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-codex-elicit-timeout")
    session_id = await _create_session(client, agent["id"])

    async def _drain_until_resolved() -> None:
        """
        Wait for the deferred ``response.elicitation_resolved`` publish.

        :returns: None.
        """
        async with asyncio.timeout(3.0):
            async for event in session_stream.subscribe(session_id):
                if event.get("type") == "response.elicitation_resolved":
                    return

    drain_task = asyncio.create_task(_drain_until_resolved())
    await asyncio.sleep(0.05)

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
        json={
            "id": 12,
            "method": "mcpServer/elicitation/request",
            "params": {
                "mode": "form",
                "message": "Pick a value",
                "requestedSchema": {"type": "object", "properties": {}},
            },
        },
    )

    assert resp.status_code == 200, resp.text
    assert resp.content == b""
    # Deferred clear — the index drops only after the grace passes
    # with no re-park, so wait for the resolved event first.
    await drain_task
    assert pending_elicitations.count_for(session_id) == 0
    pending_elicitations.reset_for_tests()


async def test_permission_request_hook_validates_tool_name(
    client: httpx.AsyncClient,
) -> None:
    """
    A request without ``tool_name`` is rejected at the route boundary
    with 400, not parked silently on the elicitation registry.

    Without this guard, a malformed payload from Claude Code would
    hang the hook for the full timeout and the UI would render a
    ``response.elicitation_request`` with an empty preview — neither
    useful nor diagnosable.
    """
    agent = await create_test_agent(client, "test-permission-validate")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json={
            "hook_event_name": "PermissionRequest",
            "tool_input": {"command": "ls"},
        },
    )
    assert resp.status_code == 400, resp.text
    assert "tool_name" in resp.text


async def test_permission_hook_finally_emits_elicitation_resolved_on_timeout(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    On hook timeout, the ``finally`` block publishes a
    ``response.elicitation_resolved`` SSE event (in addition to
    clearing the cross-session index). Multi-tab web UI clients
    rely on the SSE event to flip their copy of the
    ``ApprovalCard`` — without it, every tab the user hasn't
    actively interacted with would hold the prompt as pending
    until the user refreshes.

    Asserts on the SSE event, not just the index, because the
    chat-store consumer is the visible artifact for the
    multi-tab path.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    monkeypatch.setattr(
        sessions_route,
        "_CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S",
        0.1,
    )
    # The resolved event is deferred by the re-park grace; shrink it
    # so the 3s capture window sees the publish.
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        0.05,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-permission-timeout-resolved-event")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    captured: list[dict[str, Any]] = []

    async def _capture() -> None:
        async with asyncio.timeout(3.0):
            async for event in session_stream.subscribe(session_id):
                captured.append(event)
                if event.get("type") == "response.elicitation_resolved":
                    return

    drain_task = asyncio.create_task(_capture())
    await asyncio.sleep(0.05)

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert resp.status_code == 200, resp.text
    await drain_task

    resolved = [e for e in captured if e.get("type") == "response.elicitation_resolved"]
    assert len(resolved) == 1, (
        f"expected one elicitation_resolved on timeout, got {resolved!r}. "
        f"The PermissionRequest hook's finally block must publish "
        f"response.elicitation_resolved so other tabs / TUI clients "
        f"learn the prompt is dead."
    )
    # And the original request matches the resolved one (single
    # round trip — the id from the request must be the same id
    # cleared at the end).
    requested = [e for e in captured if e.get("type") == "response.elicitation_request"]
    assert len(requested) == 1
    assert resolved[0]["elicitation_id"] == requested[0]["elicitation_id"]
    pending_elicitations.reset_for_tests()


async def test_approval_dispatch_publishes_elicitation_resolved(
    client: httpx.AsyncClient,
) -> None:
    """
    The happy-path approval dispatch on ``POST /events`` publishes
    a ``response.elicitation_resolved`` SSE event after resolving
    the harness future. Tabs other than the one that submitted
    the verdict rely on this signal to flip their card from
    pending to resolved — without it, the second tab would stay
    frozen on the original prompt until refresh.

    Triggers the harness-future branch by registering an
    elicitation through the real ``PermissionRequest`` hook, then
    delivering an ``approval`` verdict from the test side.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-approval-dispatch-emits-resolved")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    # Capture both the request AND the resolved event in one
    # subscriber so we can verify ordering as well as presence.
    captured: list[dict[str, Any]] = []

    async def _capture() -> None:
        async with asyncio.timeout(5.0):
            async for event in session_stream.subscribe(session_id):
                captured.append(event)
                if event.get("type") == "response.elicitation_resolved":
                    return

    drain_task = asyncio.create_task(_capture())
    await asyncio.sleep(0.05)

    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )

    # Wait for the request event to surface so we know the id.
    elicit_event = await _drain_until_elicitation(session_id)
    elicitation_id = elicit_event["elicitation_id"]

    verdict = await _post_approval(client, session_id, elicitation_id, "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    await drain_task

    resolved = [e for e in captured if e.get("type") == "response.elicitation_resolved"]
    # The dispatch path AND the hook's finally each publish — both
    # are idempotent on consumers. At least one must fire.
    assert len(resolved) >= 1, (
        f"expected approval dispatch to publish elicitation_resolved, "
        f"got events {[e.get('type') for e in captured]!r}"
    )
    assert resolved[0]["elicitation_id"] == elicitation_id
    pending_elicitations.reset_for_tests()


async def _subscribe_into(
    session_id: str,
    sink: list[dict[str, Any]],
    *,
    timeout_s: float = 10.0,
) -> None:
    """
    Append every SSE event for ``session_id`` into ``sink`` until the
    enclosing task is cancelled or ``timeout_s`` elapses.

    A single long-lived subscriber (vs. :func:`_drain_until_elicitation`,
    which returns on the first elicitation) lets a test observe the
    *absence* of a later event — here, that an unrelated tool result did
    NOT publish a ``response.elicitation_resolved`` for a pending prompt.

    :param session_id: Session to subscribe to.
    :param sink: List the subscriber appends each event dict into.
    :param timeout_s: Hard cap so a leaked subscriber can't hang pytest.
    """
    try:
        async with asyncio.timeout(timeout_s):
            async for event in session_stream.subscribe(session_id):
                sink.append(event)
    except TimeoutError:
        return


async def _wait_for_event(
    sink: list[dict[str, Any]],
    predicate: Any,
    *,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """
    Poll ``sink`` until an event matching ``predicate`` appears.

    Used with :func:`_subscribe_into` so the test reads ids out of the
    same subscriber that also watches for the absence of later events
    (a second `subscribe` could miss a publish that landed before it
    registered — publish is broadcast-to-current-subscribers).

    :param sink: Event list a subscriber task is appending into.
    :param predicate: ``Callable[[dict], bool]`` selecting the event.
    :param timeout_s: Fail the test if no match arrives in this window.
    :returns: The first matching event dict.
    """
    async with asyncio.timeout(timeout_s):
        while True:
            for event in sink:
                if predicate(event):
                    return event
            await asyncio.sleep(0.01)


async def _post_external_conversation_item(
    client: httpx.AsyncClient,
    session_id: str,
    item_type: str,
    item_data: dict[str, Any],
    *,
    source_id: str,
    response_id: str,
) -> httpx.Response:
    """
    Forward one claude-native transcript item through the public route.

    Mirrors what ``claude_native_forwarder`` POSTs for an observed
    ``function_call`` / ``function_call_output`` — the path that lands
    in :func:`_publish_external_conversation_item`.

    :param client: Test HTTP client.
    :param session_id: Target session.
    :param item_type: ``"function_call"`` or ``"function_call_output"``.
    :param item_data: The item body (sans ``type``), e.g.
        ``{"call_id": "...", "output": "..."}``.
    :param source_id: Producer-stable dedup key.
    :param response_id: Turn-scoped response id the item belongs to.
    :returns: The HTTP response from the session event route, which accepted the item.
    """
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": item_type,
                "item_data": item_data,
                "source_id": source_id,
                "response_id": response_id,
            },
        },
    )
    # A rejected mirror would leave a prompt parked without exercising correlation.
    assert response.status_code < 300, response.text
    return response


async def test_non_gated_tool_output_does_not_resolve_pending_elicitation(
    client: httpx.AsyncClient,
) -> None:
    """
    An unrelated tool's ``function_call_output`` must NOT resolve a
    pending approval prompt for a different gated tool the user hasn't
    answered yet.

    Scenario (claude-native, the reported config):
    - Claude's ``PermissionRequest`` hook parks an approval for ``Bash``.
      The user has answered neither the TUI nor the web UI; the
      ``ApprovalCard`` is live and ``elicit_bash`` sits in the pending
      index.
    - Before that resolves, Claude runs an auto-allowed ``Read`` (no
      permission prompt). Its ``function_call`` + ``function_call_output``
      are forwarded as ``external_conversation_item`` POSTs.

    The old auto-resolve heuristic popped pending elicitations from
    forwarded tool observations. An unrelated ``Read`` output could
    silently resolve the ``Bash`` prompt: the web UI received
    ``response.elicitation_resolved`` and the card vanished, leaving
    "Claude is working" while the terminal stayed blocked.

    Asserts the ``Bash`` prompt survives the ``Read`` output: no
    ``elicitation_resolved`` for its id is published, and the pending
    index still counts it. Fails if forwarded tool observations start
    resolving pending permissions again.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-1594-non-gated")
    session_id = await _create_session(client, agent["id"])

    # One long-lived subscriber: it both yields the Bash elicitation id
    # and lets us assert the *absence* of a resolved event afterwards.
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    # Let the subscriber register before any publish (broadcast-only).
    await asyncio.sleep(0.05)

    # Park a gated Bash approval — nobody answers it.
    bash_payload = await _claude_permission_payload(tool_name="Bash")
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=bash_payload,
        )
    )
    bash_event = await _wait_for_event(
        captured,
        lambda e: e.get("type") == "response.elicitation_request",
    )
    bash_elicit_id = bash_event["elicitation_id"]
    # Precondition: exactly the Bash prompt is outstanding.
    assert pending_elicitations.count_for(session_id) == 1, (
        f"expected the Bash prompt to be the only pending elicitation, "
        f"got count {pending_elicitations.count_for(session_id)!r}"
    )

    # Claude runs an auto-allowed Read (no PermissionRequest), forwarded
    # as its tool_use then tool_result. Different tool, different call id.
    read_call_id = "toolu_read_1594"
    fc = await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {
            "agent": "Claude",
            "name": "Read",
            "arguments": json.dumps({"file_path": "/etc/hosts"}),
            "call_id": read_call_id,
        },
        source_id="src_read_fc_1594",
        response_id="resp_1594",
    )
    assert fc.status_code < 300, fc.text
    fco = await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": read_call_id, "output": "127.0.0.1 localhost\n"},
        source_id="src_read_fco_1594",
        response_id="resp_1594",
    )
    assert fco.status_code < 300, fco.text

    # Give the publish path time to wrongly resolve the prompt.
    await asyncio.sleep(0.2)

    # The bug: the unrelated Read output resolved the Bash prompt. If any
    # elicitation_resolved for the Bash id was published, the web UI's
    # ApprovalCard was cleared while the terminal is still blocked.
    resolved_for_bash = [
        e
        for e in captured
        if e.get("type") == "response.elicitation_resolved"
        and e.get("elicitation_id") == bash_elicit_id
    ]
    assert resolved_for_bash == [], (
        f"the auto-allowed Read tool's function_call_output "
        f"resolved the still-pending Bash approval (events: "
        f"{[e.get('type') for e in captured]!r}). Forwarded tool "
        f"observations must not pop pending permission prompts."
    )
    # Index unchanged: the sidebar/snapshot still show the Bash prompt.
    assert pending_elicitations.count_for(session_id) == 1, (
        f"expected the Bash prompt to survive the Read output, but the "
        f"index now counts {pending_elicitations.count_for(session_id)!r}"
    )

    # Cleanup: answer the Bash prompt so the parked hook returns, then
    # stop the subscriber so pytest doesn't wait out the timeout.
    verdict = await _post_approval(client, session_id, bash_elicit_id, "accept")
    assert verdict.status_code == 202, verdict.text
    await hook_task
    capture_task.cancel()
    pending_elicitations.reset_for_tests()


async def test_gated_tool_output_resolves_pending_elicitation(
    client: httpx.AsyncClient,
) -> None:
    """
    The gated tool's OWN ``function_call_output`` resolves its pending
    permission prompt promptly — the terminal-resolved fast path that
    fixes the reported "stuck for minutes" bug.

    Scenario (claude-native, the reported config): the
    ``PermissionRequest`` hook parks a ``Bash`` approval; the user
    answers in Claude's TUI, NOT the web UI, so the parked hook never
    gets a web verdict and ``request.is_disconnected()`` does not fire
    behind the Databricks Apps proxy. Claude runs the tool and the
    forwarder mirrors its ``function_call`` then ``function_call_output``.
    The output carries the SAME tool name + input as the parked prompt,
    so it must resolve the prompt now instead of leaving the badge up
    until the 300s hook timeout.

    Asserts: ``response.elicitation_resolved`` for the Bash prompt is
    published, the pending index drops to 0, and the parked hook POST
    returns ``200`` with an empty body (fail-ask — Claude already has
    its TUI answer). Positive counterpart to
    ``test_non_gated_tool_output_does_not_resolve_pending_elicitation``.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-terminal-resolved")
    session_id = await _create_session(client, agent["id"])

    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)

    # Park a gated Bash approval — nobody answers it via the web UI.
    bash_payload = await _claude_permission_payload(tool_name="Bash")
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=bash_payload,
        )
    )
    bash_event = await _wait_for_event(
        captured,
        lambda e: e.get("type") == "response.elicitation_request",
    )
    bash_elicit_id = bash_event["elicitation_id"]
    assert pending_elicitations.count_for(session_id) == 1, (
        f"expected the Bash prompt to be parked, got "
        f"{pending_elicitations.count_for(session_id)!r}"
    )

    # The user answered in the TUI; Claude runs the gated Bash and the
    # forwarder mirrors its tool_use then tool_result. Same tool name AND
    # input as the parked prompt → correlated to this prompt.
    bash_call_id = "toolu_bash_resolved"
    fc = await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {
            "agent": "Claude",
            "name": "Bash",
            "arguments": json.dumps(bash_payload["tool_input"]),
            "call_id": bash_call_id,
        },
        source_id="src_bash_fc",
        response_id="resp_bash",
    )
    assert fc.status_code < 300, fc.text
    fco = await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": bash_call_id, "output": "total 0\n"},
        source_id="src_bash_fco",
        response_id="resp_bash",
    )
    assert fco.status_code < 300, fco.text

    # The mirrored result resolves the prompt: elicitation_resolved fires,
    # the parked hook POST returns 200 empty body (fail-ask), index → 0.
    resolved = await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_resolved"
            and e.get("elicitation_id") == bash_elicit_id
        ),
    )
    assert resolved["elicitation_id"] == bash_elicit_id
    hook_resp = await hook_task
    assert hook_resp.status_code == 200, hook_resp.text
    assert not hook_resp.content, (
        f"terminal-resolved prompt must return empty body (fail-ask), got {hook_resp.content!r}"
    )
    assert pending_elicitations.count_for(session_id) == 0, (
        f"expected the Bash prompt to clear off the mirrored result, but "
        f"the index still counts {pending_elicitations.count_for(session_id)!r}"
    )

    capture_task.cancel()
    pending_elicitations.reset_for_tests()


async def test_tool_output_resolves_only_the_matching_same_name_prompt(
    client: httpx.AsyncClient,
) -> None:
    """
    With two same-named prompts parked, a tool result clears only the
    one whose input matches — not the other, and not both.

    Guards the correlation's input disambiguation. Claude blocks
    per-prompt so two outstanding ``Bash`` approvals is rare, but a
    parallel gated batch can park two at once; a mirrored result for one
    specific command must resolve exactly that prompt. Without input
    matching the fast path would fall back to resolving an arbitrary
    same-named prompt — the kind of mis-resolution this guards against.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-terminal-resolved-match")
    session_id = await _create_session(client, agent["id"])

    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)

    # Park two Bash prompts with distinct inputs.
    payload_a = {**await _claude_permission_payload("Bash"), "tool_input": {"command": "ls"}}
    payload_b = {**await _claude_permission_payload("Bash"), "tool_input": {"command": "rm x"}}
    hook_a = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload_a)
    )
    elicit_a = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]
    hook_b = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload_b)
    )
    elicit_b = (
        await _wait_for_event(
            captured,
            lambda e: (
                e.get("type") == "response.elicitation_request"
                and e.get("elicitation_id") != elicit_a
            ),
        )
    )["elicitation_id"]
    assert pending_elicitations.count_for(session_id) == 2

    # Mirror the result for command "rm x" (prompt B) only.
    call_id = "toolu_bash_b"
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {
            "agent": "Claude",
            "name": "Bash",
            "arguments": json.dumps({"command": "rm x"}),
            "call_id": call_id,
        },
        source_id="src_fc_b",
        response_id="resp_b",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": call_id, "output": "done\n"},
        source_id="src_fco_b",
        response_id="resp_b",
    )

    # Prompt B resolves; prompt A stays live.
    await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_resolved"
            and e.get("elicitation_id") == elicit_b
        ),
    )
    # Give any wrong resolution of A a chance to surface before asserting.
    await asyncio.sleep(0.1)
    resolved_a = [
        e
        for e in captured
        if e.get("type") == "response.elicitation_resolved" and e.get("elicitation_id") == elicit_a
    ]
    assert resolved_a == [], "prompt A (command 'ls') must stay live"
    assert pending_elicitations.count_for(session_id) == 1
    assert (await hook_b).status_code == 200

    # Cleanup: resolve A via web verdict so its parked hook returns.
    verdict = await _post_approval(client, session_id, elicit_a, "accept")
    assert verdict.status_code == 202, verdict.text
    await hook_a
    capture_task.cancel()
    pending_elicitations.reset_for_tests()


_IDENTICAL_QUESTION = {
    "questions": [
        {
            "question": "Which bridge?",
            "header": "Bridge",
            "options": [{"label": "Keep overlay"}, {"label": "Try PYTHONPATH"}],
            "multiSelect": False,
        }
    ]
}


async def test_result_of_another_identical_question_keeps_the_wait_parked(
    client: httpx.AsyncClient,
) -> None:
    """
    A result for the other copy of a repeated question must not end this wait.

    Claude can ask the same AskUserQuestion twice. Its PermissionRequest has no
    tool_use_id, so the other copy's result matches this prompt by tool and
    input. Only this prompt's own result settles it, and the hook learns the
    terminal settled it from the response header, with an empty body.
    """
    agent = await create_test_agent(client, "test-identical-question-result")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)

    payload = {
        **await _claude_permission_payload("AskUserQuestion"),
        "tool_input": _IDENTICAL_QUESTION,
    }
    hook = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_id = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]

    for call_id in ("toolu_question_own", "toolu_question_other"):
        await _post_external_conversation_item(
            client,
            session_id,
            "function_call",
            {
                "agent": "Claude",
                "name": "AskUserQuestion",
                "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
                "call_id": call_id,
            },
            source_id=f"src_fc_{call_id}",
            response_id="resp_question",
        )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_other", "output": "answered"},
        source_id="src_fco_other",
        response_id="resp_question",
    )
    # The hook must stay parked through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook.done(), "the other identical call's result ended this question's wait"
    assert not [
        e
        for e in captured
        if e.get("type") == "response.elicitation_resolved"
        and e.get("elicitation_id") == elicitation_id
    ]

    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_own", "output": "answered"},
        source_id="src_fco_own",
        response_id="resp_question",
    )
    response = await asyncio.wait_for(hook, timeout=budget(5.0))
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") == "1"
    capture_task.cancel()


async def test_re_mirrored_earlier_question_result_does_not_end_a_new_wait(
    client: httpx.AsyncClient,
) -> None:
    """
    An earlier identical question's call and result, mirrored again, must not end a new wait.

    The earlier question was answered before the new one parked, so its call
    and result were already mirrored. Mirroring them again is a re-delivery,
    and it must not settle the prompt parked afterwards.
    """
    agent = await create_test_agent(client, "test-re-mirrored-question-result")
    session_id = await _create_session(client, agent["id"])
    earlier_call = {
        "agent": "Claude",
        "name": "AskUserQuestion",
        "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
        "call_id": "toolu_question_earlier",
    }
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        earlier_call,
        source_id="src_fc_earlier",
        response_id="resp_earlier",
    )
    earlier_output = {"call_id": "toolu_question_earlier", "output": "answered before"}
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        earlier_output,
        source_id="src_fco_earlier",
        response_id="resp_earlier",
    )
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)
    payload = {
        **await _claude_permission_payload("AskUserQuestion"),
        "tool_input": _IDENTICAL_QUESTION,
    }
    hook = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_id = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]

    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        earlier_call,
        source_id="src_fc_earlier_again",
        response_id="resp_earlier",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        earlier_output,
        source_id="src_fco_earlier_again",
        response_id="resp_earlier",
    )
    # The hook must stay parked through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook.done(), "a re-mirrored earlier call and result ended the new question's wait"

    verdict = await _post_approval(client, session_id, elicitation_id, "accept")
    assert verdict.status_code == 202, verdict.text
    response = await asyncio.wait_for(hook, timeout=budget(5.0))
    assert response.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    capture_task.cancel()


async def test_web_answer_to_one_identical_question_does_not_clear_its_twin(
    client: httpx.AsyncClient,
) -> None:
    """
    A web answer to one of two identical questions must not settle the other.

    The answered question's tool result is mirrored with no mirrored call for
    the twin. That result belongs to the web answer, so it must not clear the
    twin, which the terminal answer for the twin's own call still settles.
    """
    agent = await create_test_agent(client, "test-web-answered-twin-question")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)
    payload = {
        **await _claude_permission_payload("AskUserQuestion"),
        "tool_input": _IDENTICAL_QUESTION,
    }
    hook_one = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_one = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]
    hook_two = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_request"
            and e.get("elicitation_id") != elicitation_one
        ),
    )

    verdict = await _post_approval(client, session_id, elicitation_one, "accept")
    assert verdict.status_code == 202, verdict.text
    answered = await asyncio.wait_for(hook_one, timeout=budget(5.0))
    assert answered.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    # Claude runs the answered question's call. Its twin's call is never mirrored.
    question_call = {
        "agent": "Claude",
        "name": "AskUserQuestion",
        "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
        "call_id": "toolu_question_answered",
    }
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        question_call,
        source_id="src_fc_answered",
        response_id="resp_answered",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_answered", "output": "answered"},
        source_id="src_fco_answered",
        response_id="resp_answered",
    )
    # The twin's wait must stay open through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook_two.done(), "the web-answered question's result settled its identical twin"

    # The twin's own call, mirrored later, still settles it in the terminal.
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {**question_call, "call_id": "toolu_question_twin"},
        source_id="src_fc_twin",
        response_id="resp_twin",
    )
    await _post_external_conversation_item(
        client,
        session_id,
        "function_call_output",
        {"call_id": "toolu_question_twin", "output": "answered"},
        source_id="src_fco_twin",
        response_id="resp_twin",
    )
    response = await asyncio.wait_for(hook_two, timeout=budget(5.0))
    assert response.status_code == 200
    assert response.headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") == "1"
    capture_task.cancel()


async def test_policy_approval_does_not_absorb_the_terminal_answer_to_claudes_own_prompt(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A web-approved policy ASK must not keep Claude's own prompt for the same call parked.

    A policy ALLOW leaves Claude's own permission gate to ask, so the same Bash
    call then parks a PermissionRequest. Answered in the terminal, its result
    clears that card; the earlier policy approval settled a different gate.
    """
    from tests.server.integration.test_sessions_policy_evaluate import (
        _patch_default_policies,
    )

    _patch_default_policies(
        monkeypatch, "tests.server.integration.test_sessions_policy_evaluate._ask_for_bash"
    )
    agent = await create_test_agent(client, "test-policy-then-permission")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)
    payload = await _claude_permission_payload("Bash")

    evaluate = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/policies/evaluate",
            json=_policy_tool_call_request("Bash", payload["tool_input"]),
        )
    )
    policy_elicitation = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]
    verdict = await _post_approval(client, session_id, policy_elicitation, "accept")
    assert verdict.status_code == 202, verdict.text
    policy_response = await asyncio.wait_for(evaluate, timeout=budget(5.0))
    assert policy_response.json()["result"] == "POLICY_ACTION_ALLOW"

    hook = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_request"
            and e.get("elicitation_id") != policy_elicitation
        ),
    )
    for item_type, item_data in (
        (
            "function_call",
            {
                "agent": "Claude",
                "name": "Bash",
                "arguments": json.dumps(payload["tool_input"], separators=(",", ":")),
                "call_id": "toolu_policy_bash",
            },
        ),
        ("function_call_output", {"call_id": "toolu_policy_bash", "output": "listed"}),
    ):
        await _post_external_conversation_item(
            client,
            session_id,
            item_type,
            item_data,
            source_id=f"src_{item_type}_policy_bash",
            response_id="resp_policy_bash",
        )
    done, _pending = await asyncio.wait({hook}, timeout=budget(5.0))
    if hook not in done:
        hook.cancel()
        raise AssertionError("the policy approval kept Claude's own prompt parked")
    response = hook.result()
    assert response.status_code == 200
    assert response.headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") == "1"
    capture_task.cancel()


@pytest.mark.parametrize(
    ("filler", "command_length"),
    [("x", 16), ("\x7f", 60 * 1024), ("x", 70 * 1024)],
    ids=[
        "small-input-keeps-twin",
        "escape-heavy-input-under-the-cap-keeps-twin",
        "oversized-input-records-no-credit",
    ],
)
async def test_web_answer_credit_covers_only_inputs_within_the_size_cap(
    client: httpx.AsyncClient, filler: str, command_length: int
) -> None:
    """
    Only a prompt within the size cap gets a credit; an oversized one keeps its twin parked.

    With two identical Bash prompts parked, the web-answered one's result is
    absorbed by its credit, so the twin stays parked. That holds for an input
    whose mirrored arguments escape to six times its body size (DEL becomes
    ``\u007f``). An oversized input gets no credit, but its uncertain verdict
    still declines the terminal shortcut, so the twin stays parked too.
    """
    agent = await create_test_agent(client, "test-web-answer-credit-size-cap")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)
    tool_input = {"command": "echo " + filler * command_length}
    payload = {**await _claude_permission_payload("Bash"), "tool_input": tool_input}
    hook_one = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_one = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]
    hook_two = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_two = (
        await _wait_for_event(
            captured,
            lambda e: (
                e.get("type") == "response.elicitation_request"
                and e.get("elicitation_id") != elicitation_one
            ),
        )
    )["elicitation_id"]
    verdict = await _post_approval(client, session_id, elicitation_one, "accept")
    assert verdict.status_code == 202, verdict.text
    await asyncio.wait_for(hook_one, timeout=budget(5.0))

    for item_type, item_data in (
        (
            "function_call",
            {
                "agent": "Claude",
                "name": "Bash",
                "arguments": json.dumps(tool_input, separators=(",", ":")),
                "call_id": "toolu_answered_bash",
            },
        ),
        ("function_call_output", {"call_id": "toolu_answered_bash", "output": "done"}),
    ):
        await _post_external_conversation_item(
            client,
            session_id,
            item_type,
            item_data,
            source_id=f"src_{item_type}_answered_bash",
            response_id="resp_answered_bash",
        )
    # The twin must stay parked through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook_two.done(), "the web-answered prompt's result cleared its twin"
    verdict = await _post_approval(client, session_id, elicitation_two, "accept")
    assert verdict.status_code == 202, verdict.text
    await asyncio.wait_for(hook_two, timeout=budget(5.0))
    capture_task.cancel()


async def test_oversized_question_answered_on_web_leaves_its_identical_twin_its_card(
    client: httpx.AsyncClient,
) -> None:
    """
    An oversized web-answered question must leave its identical twin's card up.

    The answered question's result is mirrored before the twin's call, and its
    input is too large to credit. Settling the twin as resolved elsewhere would
    drop its card and skip the chat-text fallback, leaving Claude's picker waiting.
    """
    oversized_question = {
        "questions": [
            {
                "question": "Which bridge? " + "x" * (70 * 1024),
                "header": "Bridge",
                "options": [{"label": "Keep overlay"}, {"label": "Try PYTHONPATH"}],
                "multiSelect": False,
            }
        ]
    }
    agent = await create_test_agent(client, "test-oversized-question-web-answer")
    session_id = await _create_session(client, agent["id"])
    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)
    payload = {
        **await _claude_permission_payload("AskUserQuestion"),
        "tool_input": oversized_question,
    }
    hook_answered = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_answered = (
        await _wait_for_event(
            captured,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]
    hook_twin = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=payload)
    )
    elicitation_twin = (
        await _wait_for_event(
            captured,
            lambda e: (
                e.get("type") == "response.elicitation_request"
                and e.get("elicitation_id") != elicitation_answered
            ),
        )
    )["elicitation_id"]

    verdict = await _post_approval(client, session_id, elicitation_answered, "accept")
    assert verdict.status_code == 202, verdict.text
    answered = await asyncio.wait_for(hook_answered, timeout=budget(5.0))
    assert answered.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    # Claude runs the answered question's call. The twin's call is not mirrored yet.
    question_arguments = json.dumps(oversized_question, separators=(",", ":"))
    for item_type, item_data in (
        (
            "function_call",
            {
                "agent": "Claude",
                "name": "AskUserQuestion",
                "arguments": question_arguments,
                "call_id": "toolu_question_oversized_answered",
            },
        ),
        (
            "function_call_output",
            {"call_id": "toolu_question_oversized_answered", "output": "answered"},
        ),
    ):
        await _post_external_conversation_item(
            client,
            session_id,
            item_type,
            item_data,
            source_id=f"src_{item_type}_oversized_answered",
            response_id="resp_oversized_answered",
        )
    # The twin must keep its card through this window; there is no condition to poll for.
    await asyncio.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- negative wait window
    assert not hook_twin.done(), "the oversized answered question's result settled its twin"
    assert not [
        e
        for e in captured
        if e.get("type") == "response.elicitation_resolved"
        and e.get("elicitation_id") == elicitation_twin
    ]

    verdict = await _post_approval(client, session_id, elicitation_twin, "accept")
    assert verdict.status_code == 202, verdict.text
    response = await asyncio.wait_for(hook_twin, timeout=budget(5.0))
    assert response.headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") is None
    assert response.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    capture_task.cancel()


async def test_web_answer_credit_in_one_session_does_not_absorb_another_sessions_result(
    client: httpx.AsyncClient,
) -> None:
    """
    A web answer in one session must not absorb an identical result in another.

    Each session's credits stand alone, so a prompt parked in the second
    session settles from its own terminal answer.
    """
    agent = await create_test_agent(client, "test-cross-session-web-answer-credit")
    answered_session = await _create_session(client, agent["id"])
    waiting_session = await _create_session(client, agent["id"])
    payload = {
        **await _claude_permission_payload("AskUserQuestion"),
        "tool_input": _IDENTICAL_QUESTION,
    }

    captured_answered: list[dict[str, Any]] = []
    capture_answered = asyncio.create_task(_subscribe_into(answered_session, captured_answered))
    await asyncio.sleep(0.05)
    hook_answered = asyncio.create_task(
        client.post(f"/v1/sessions/{answered_session}/hooks/permission-request", json=payload)
    )
    elicitation_answered = (
        await _wait_for_event(
            captured_answered,
            lambda e: e.get("type") == "response.elicitation_request",
        )
    )["elicitation_id"]
    verdict = await _post_approval(client, answered_session, elicitation_answered, "accept")
    assert verdict.status_code == 202, verdict.text
    await asyncio.wait_for(hook_answered, timeout=budget(5.0))
    capture_answered.cancel()

    captured_waiting: list[dict[str, Any]] = []
    capture_waiting = asyncio.create_task(_subscribe_into(waiting_session, captured_waiting))
    await asyncio.sleep(0.05)
    hook_waiting = asyncio.create_task(
        client.post(f"/v1/sessions/{waiting_session}/hooks/permission-request", json=payload)
    )
    await _wait_for_event(
        captured_waiting,
        lambda e: e.get("type") == "response.elicitation_request",
    )
    await _post_external_conversation_item(
        client,
        waiting_session,
        "function_call",
        {
            "agent": "Claude",
            "name": "AskUserQuestion",
            "arguments": json.dumps(_IDENTICAL_QUESTION, separators=(",", ":")),
            "call_id": "toolu_question_waiting",
        },
        source_id="src_fc_waiting",
        response_id="resp_waiting",
    )
    await _post_external_conversation_item(
        client,
        waiting_session,
        "function_call_output",
        {"call_id": "toolu_question_waiting", "output": "answered"},
        source_id="src_fco_waiting",
        response_id="resp_waiting",
    )
    done, _pending = await asyncio.wait({hook_waiting}, timeout=budget(5.0))
    if hook_waiting not in done:
        hook_waiting.cancel()
        raise AssertionError("a web answer in another session absorbed this session's result")
    assert hook_waiting.result().headers.get("X-Omnigent-Elicitation-Resolved-Elsewhere") == "1"
    capture_waiting.cancel()


async def test_pre_permission_tool_call_does_not_deny_permission_hook(
    client: httpx.AsyncClient,
) -> None:
    """
    A same-tool ``function_call`` observed before the user verdict must
    not wake the parked Claude ``PermissionRequest`` hook as a deny.

    Claude Code 2.1.157 writes the ``Edit`` tool-use record to its
    transcript before the PermissionRequest command hook has returned.
    The old auto-resolve path treated that forwarded ``function_call``
    as proof that the user approved in the terminal, resolved the hook
    future with ``cancel``, and the hook mapped every non-``accept``
    result to ``decision.behavior == "deny"``. This reproduces that
    order: hook publishes approval, the transcript forwards ``Edit``,
    then the web UI accepts. The final hook response must still allow.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-permission-edit-pre-call")
    session_id = await _create_session(client, agent["id"])

    captured: list[dict[str, Any]] = []
    capture_task = asyncio.create_task(_subscribe_into(session_id, captured))
    await asyncio.sleep(0.05)

    edit_payload = await _claude_permission_payload(tool_name="Edit")
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=edit_payload,
        )
    )
    edit_event = await _wait_for_event(
        captured,
        lambda e: e.get("type") == "response.elicitation_request",
    )
    edit_elicit_id = edit_event["elicitation_id"]

    # Newer Claude writes the tool_use before the PermissionRequest
    # hook has returned. Forwarding that item must not resolve the
    # parked hook as a cancel/deny.
    fc = await _post_external_conversation_item(
        client,
        session_id,
        "function_call",
        {
            "agent": "Claude",
            "name": "Edit",
            "arguments": json.dumps(
                {
                    "file_path": "/tmp/TODO.md",
                    "old_string": "x",
                    "new_string": "x\n",
                }
            ),
            "call_id": "toolu_edit_pre_permission",
        },
        source_id="src_edit_fc_pre_permission",
        response_id="resp_edit_pre_permission",
    )
    assert fc.status_code < 300, fc.text

    await asyncio.sleep(0.1)
    assert not hook_task.done(), (
        "Forwarding a same-tool function_call before the approval verdict "
        "must not finish the PermissionRequest hook."
    )
    assert pending_elicitations.count_for(session_id) == 1, (
        f"Edit prompt should remain pending until approval, got "
        f"{pending_elicitations.count_for(session_id)!r}"
    )

    verdict = await _post_approval(client, session_id, edit_elicit_id, "accept")
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text
    decision = resp.json()["hookSpecificOutput"]["decision"]
    assert decision == {"behavior": "allow"}

    resolved_for_edit = await _wait_for_event(
        captured,
        lambda e: (
            e.get("type") == "response.elicitation_resolved"
            and e.get("elicitation_id") == edit_elicit_id
        ),
    )
    assert resolved_for_edit["elicitation_id"] == edit_elicit_id
    assert pending_elicitations.count_for(session_id) == 0, (
        f"Edit prompt should clear after approval, got "
        f"{pending_elicitations.count_for(session_id)!r}"
    )

    capture_task.cancel()
    pending_elicitations.reset_for_tests()


async def test_hook_returns_verdict_when_disconnect_poll_swallows_its_cancel(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A verdict releases the hook even if the disconnect watcher ignores
    its cancellation.

    Regression test for the gate's cleanup-cancellation race: the gate's cleanup cancels the
    disconnect-watcher task and awaits it. Starlette's
    ``is_disconnected()`` runs inside a pre-cancelled anyio cancel
    scope, and a cancel landing in that window is coalesced with the
    scope's own cancellation and swallowed — the watcher survives and
    the old unbounded ``await race_task`` wedged the request for the
    gate's full timeout (24h on this path), hanging CI workers. The
    stub watcher below swallows its cancel deterministically; the hook
    must still return the verdict within the bounded reap window.
    """
    swallowed_cancel = asyncio.Event()
    stop_watcher = asyncio.Event()

    async def _cancellation_immune_poll(_request: Any) -> None:
        # Deterministic stand-in for the swallowed-cancel race: keep
        # running after Task.cancel(), exactly like a poller whose
        # CancelledError was absorbed by an anyio scope unwind.
        while not stop_watcher.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                swallowed_cancel.set()

    monkeypatch.setattr(
        sessions_route,
        "_poll_request_disconnect",
        _cancellation_immune_poll,
    )
    # Short reap cap so the test proves the bound, not just outlasts it.
    # raising=False: on a tree without the bounded reap the constant
    # doesn't exist; the test must then fail on the wedge itself (the
    # 5s timeout below), not on the patch.
    monkeypatch.setattr(sessions_route, "_RACE_TASK_REAP_TIMEOUT_S", 0.2, raising=False)

    agent = await create_test_agent(client, "test-permission-swallowed-cancel")
    session_id = await _create_session(client, agent["id"])
    payload = await _claude_permission_payload()

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )
    try:
        event = await drain_task
        verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
        assert verdict.status_code == 202, verdict.text

        # The whole point: the verdict must release the hook promptly.
        # Pre-fix, the gate's cleanup awaited the cancellation-immune
        # watcher forever and this timed out.
        async with asyncio.timeout(5.0):
            resp = await hook_task
        assert resp.status_code == 200, resp.text
        assert resp.json()["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
        # Prove the scenario actually exercised the swallow path — if the
        # watcher was never cancelled (or its cancel propagated), this
        # test silently degrades into a plain allow round-trip.
        assert swallowed_cancel.is_set(), (
            "watcher never saw (and swallowed) a cancellation — the gate "
            "cleanup did not cancel the disconnect watcher"
        )
    finally:
        stop_watcher.set()
        if not hook_task.done():
            hook_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hook_task


_CODEX_REPARK_PAYLOAD: dict[str, Any] = {
    "id": 12,
    "method": "mcpServer/elicitation/request",
    "params": {
        "threadId": "thread_rp",
        "turnId": "turn_rp",
        "serverName": "files",
        "mode": "form",
        "message": "Overwrite the file?",
        "requestedSchema": {"type": "object", "properties": {"ok": {"type": "string"}}},
    },
}


@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_harness_hook_repark_after_disconnect_keeps_card_pending(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    """A reconnect keeps one pending card and returns the hook-specific verdict."""
    from omnigent.runtime import pending_elicitations

    disconnect_calls = 0

    async def _disconnect_first_call_only(_request: Any) -> None:
        """Sever the first poll; keep later requests connected."""
        nonlocal disconnect_calls
        disconnect_calls += 1
        if disconnect_calls == 1:
            await asyncio.sleep(0.01)
            return
        await asyncio.Event().wait()

    monkeypatch.setattr(
        sessions_route,
        "_poll_request_disconnect",
        _disconnect_first_call_only,
    )
    # Wide enough that the re-park always lands before the grace expires.
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        1.0,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-harness-repark")
    session_id = await _create_session(client, agent["id"])

    hook = "codex-elicitation-request" if harness == "codex" else "pi-extension-ui"
    payload = (
        _CODEX_REPARK_PAYLOAD
        if harness == "codex"
        else {
            "elicitation_id": "elicit_pi_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "request": {"method": "confirm", "title": "Continue?"},
        }
    )
    first = await client.post(
        f"/v1/sessions/{session_id}/hooks/{hook}",
        json=payload,
    )
    assert first.status_code == 200, first.text
    if harness == "codex":
        assert first.content == b"", f"severed poll should fail-ask, got {first.content!r}"
    else:
        assert first.json() == {"type": "extension_ui_response", "id": "", "confirmed": False}
    deferred_tasks = set(sessions_route._deferred_elicitation_clear_tasks)
    assert len(deferred_tasks) == 1

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/{hook}",
            json=payload,
        )
    )
    event = await drain_task
    if harness == "codex":
        assert event["params"]["codex_request_id"] == 12
    else:
        assert event["elicitation_id"] == payload["elicitation_id"]

    # Run the deferred clear to completion: it must see the re-park and no-op.
    for task in deferred_tasks:
        await asyncio.wait_for(task, timeout=5.0)
    assert pending_elicitations.count_for(session_id) == 1

    verdict = await _post_approval(
        client,
        session_id,
        event["elicitation_id"],
        "accept",
        content={"ok": "yes"},
    )
    assert verdict.status_code == 202, verdict.text
    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == (
        {"action": "accept", "content": {"ok": "yes"}, "_meta": None}
        if harness == "codex"
        else {"type": "extension_ui_response", "id": "", "confirmed": True}
    )
    pending_elicitations.reset_for_tests()


async def test_codex_hook_gap_verdict_returned_on_repost(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    held_repark_grace: asyncio.Event,
) -> None:
    """
    A verdict landing between a severed codex poll and its retry is
    handed to the retry via the pre-resolved tombstone, mapped into
    Codex's JSON-RPC result shape.

    Without it the retry would re-publish the prompt and fail-ask
    later — the click dropped, the codex sub-agent still blocked.
    """
    from omnigent.runtime import pending_elicitations

    async def _disconnect_immediately(_request: Any) -> None:
        """Sever each hook poll without a timing dependency."""
        return

    monkeypatch.setattr(
        sessions_route,
        "_poll_request_disconnect",
        _disconnect_immediately,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-codex-gap-verdict")
    session_id = await _create_session(client, agent["id"])

    collector = await start_session_stream_collector(session_id)
    try:
        first = await client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=_CODEX_REPARK_PAYLOAD,
        )
        assert first.status_code == 200, first.text
        assert first.content == b""
        event = await collector.next_event()
        assert event["type"] == "response.elicitation_request"
        await asyncio.wait_for(held_repark_grace.wait(), timeout=budget(5.0))
        assert pending_elicitations.count_for(session_id) == 1
        assert event["elicitation_id"] not in sessions_route._harness_elicitation_registry

        # Verdict arrives while no poll is parked and cleanup is still waiting.
        verdict = await _post_approval(
            client,
            session_id,
            event["elicitation_id"],
            "accept",
            content={"ok": "go"},
        )
        assert verdict.status_code == 202, verdict.text
        assert pending_elicitations.count_for(session_id) == 0

        # The retry must consume the saved verdict instead of publishing again.
        second = await client.post(
            f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
            json=_CODEX_REPARK_PAYLOAD,
        )
        assert second.status_code == 200, second.text
        assert second.json() == {"action": "accept", "content": {"ok": "go"}, "_meta": None}
    finally:
        await collector.stop()
        pending_elicitations.reset_for_tests()


# ── Antigravity elicitation hook tests ──────────────────────────────────────


async def test_antigravity_elicitation_hook_accept_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Antigravity ``antigravity-elicitation-request`` hook: accept path.

    The bridge POSTs ``{"elicitation_id": ..., "params": {...}}``; the
    hook parks on the shared elicitation registry, the web ``approval``
    event resolves it, and the hook returns the raw
    ``ElicitationResult`` (action + content + _meta) so the bridge can
    deliver the answer to agy.  This is simpler than the codex hook:
    the endpoint does NOT build a JSON-RPC envelope — the bridge does
    that with ``to_interaction_payload``.

    :param client: Test HTTP client.
    :returns: None.
    """
    agent = await create_test_agent(client, "test-agy-elicit-accept")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = "elicit_agy_00000000000000000000000000000001"
    params_body = {
        "mode": "form",
        "message": "Antigravity needs your input",
        "phase": "agy_ask_question",
        "policy_name": "agy_native_ask_question",
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
            json={"elicitation_id": elicitation_id, "params": params_body},
        )
    )

    event = await drain_task
    assert event["elicitation_id"] == elicitation_id
    assert event["params"]["message"] == "Antigravity needs your input"
    assert event["params"]["phase"] == "agy_ask_question"

    verdict = await _post_approval(
        client,
        session_id,
        elicitation_id,
        "accept",
        content={"selectedOptionIds": ["1"]},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "action": "accept",
        "content": {"selectedOptionIds": ["1"]},
    }


async def test_antigravity_elicitation_hook_accept_persist_round_trip(
    client: httpx.AsyncClient,
) -> None:
    """
    Antigravity elicitation hook: an always-allow accept keeps ``_meta.persist``.

    When a web approver picks one of agy's always-allow entries, the verdict
    carries ``_meta.persist``. The hook must return that metadata verbatim so
    the bridge types agy's persist menu entry rather than a one-time approve.

    :param client: Test HTTP client.
    :returns: None.
    """
    agent = await create_test_agent(client, "test-agy-elicit-persist")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = "elicit_agy_00000000000000000000000000000003"
    params_body = {
        "mode": "form",
        "message": "Antigravity wants to run a command",
        "phase": "agy_permission",
        "policy_name": "agy_native_permission",
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
            json={"elicitation_id": elicitation_id, "params": params_body},
        )
    )

    event = await drain_task
    assert event["elicitation_id"] == elicitation_id
    assert event["params"]["phase"] == "agy_permission"

    verdict = await _post_approval(
        client,
        session_id,
        elicitation_id,
        "accept",
        meta={"persist": "always"},
    )
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "action": "accept",
        "content": None,
        "_meta": {"persist": "always"},
    }


async def test_antigravity_elicitation_hook_decline_round_trip(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected tool is returned to agy without interrupting the turn."""
    forwarded = AsyncMock()
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_hooks._forward_session_change_to_runner",
        forwarded,
    )
    agent = await create_test_agent(client, "test-agy-elicit-decline")
    session_id = await _create_session(client, agent["id"])
    elicitation_id = "elicit_agy_00000000000000000000000000000002"
    params_body = {
        "mode": "form",
        "message": "Antigravity wants to run a command",
        "phase": "agy_permission",
        "policy_name": "agy_native_permission",
    }

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
            json={"elicitation_id": elicitation_id, "params": params_body},
        )
    )

    event = await drain_task
    assert event["elicitation_id"] == elicitation_id

    verdict = await _post_approval(client, session_id, elicitation_id, "decline")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"action": "decline", "content": None}
    forwarded.assert_not_awaited()


async def test_antigravity_elicitation_hook_timeout_returns_empty_200(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Antigravity elicitation hook: timeout path returns empty 200.

    When the user does not resolve the elicitation within the hook
    timeout, the endpoint returns ``200`` with an empty body so the
    bridge's ``request_elicitation`` callable gets ``None`` and can
    leave agy's WAITING step to time out on its own.

    :param client: Test HTTP client.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.runtime import pending_elicitations, session_stream

    monkeypatch.setattr(
        sessions_route,
        "_ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S",
        0.1,
    )
    monkeypatch.setattr(
        sessions_route,
        "_HARNESS_ELICITATION_REPARK_GRACE_S",
        0.05,
    )
    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "test-agy-elicit-timeout")
    session_id = await _create_session(client, agent["id"])

    async def _drain_until_resolved() -> None:
        """
        Wait for the deferred ``response.elicitation_resolved`` publish.

        :returns: None.
        """
        async with asyncio.timeout(3.0):
            async for event in session_stream.subscribe(session_id):
                if event.get("type") == "response.elicitation_resolved":
                    return

    drain_task = asyncio.create_task(_drain_until_resolved())
    await asyncio.sleep(0.05)

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
        json={
            "elicitation_id": "elicit_agy_00000000000000000000000000000099",
            "params": {
                "mode": "form",
                "message": "Antigravity needs your input",
            },
        },
    )

    assert resp.status_code == 200, resp.text
    assert resp.content == b""
    await drain_task
    assert pending_elicitations.count_for(session_id) == 0
    pending_elicitations.reset_for_tests()


async def test_antigravity_elicitation_hook_rejects_malformed_id(
    client: httpx.AsyncClient,
) -> None:
    """
    Antigravity elicitation hook: an id outside the bridge's shape returns 400.

    :param client: Test HTTP client.
    :returns: None.
    """
    agent = await create_test_agent(client, "test-agy-elicit-badid")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
        json={
            "elicitation_id": "elicit_agy_not-hex",
            "params": {"mode": "form", "message": "Antigravity needs your input"},
        },
    )

    assert resp.status_code == 400, resp.text


async def test_antigravity_elicitation_hook_refuses_id_pending_for_another_session(
    client: httpx.AsyncClient,
) -> None:
    """
    A hook call may not park on an id another session has pending.

    The refused call gets 400 and leaves the owning session's waiter in place,
    so that session's verdict still resolves its own hook.

    :param client: Test HTTP client.
    :returns: None.
    """
    agent = await create_test_agent(client, "test-agy-elicit-foreign")
    owner_session_id = await _create_session(client, agent["id"])
    other_session_id = await _create_session(client, agent["id"])
    elicitation_id = "elicit_agy_00000000000000000000000000000004"
    params_body = {
        "mode": "form",
        "message": "Antigravity needs your input",
        "phase": "agy_ask_question",
        "policy_name": "agy_native_ask_question",
    }
    hook_path = "/hooks/antigravity-elicitation-request"

    drain_task = asyncio.create_task(_drain_until_elicitation(owner_session_id))
    await asyncio.sleep(0.05)
    owner_hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{owner_session_id}{hook_path}",
            json={"elicitation_id": elicitation_id, "params": params_body},
        )
    )
    await drain_task

    refused = await client.post(
        f"/v1/sessions/{other_session_id}{hook_path}",
        json={"elicitation_id": elicitation_id, "params": params_body},
    )
    assert refused.status_code == 400, refused.text

    verdict = await _post_approval(
        client,
        owner_session_id,
        elicitation_id,
        "accept",
        content={"selectedOptionIds": ["1"]},
    )
    assert verdict.status_code == 202, verdict.text
    owner_resp = await owner_hook_task
    assert owner_resp.status_code == 200, owner_resp.text
    assert owner_resp.json() == {
        "action": "accept",
        "content": {"selectedOptionIds": ["1"]},
    }


async def test_antigravity_elicitation_hook_rejects_invalid_json(
    client: httpx.AsyncClient,
) -> None:
    """
    Antigravity elicitation hook: malformed JSON body returns 400.

    :param client: Test HTTP client.
    :returns: None.
    """
    agent = await create_test_agent(client, "test-agy-elicit-badjson")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
        content=b"not-json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400, resp.text


async def test_antigravity_elicitation_hook_rejects_non_dict_body(
    client: httpx.AsyncClient,
) -> None:
    """
    Antigravity elicitation hook: non-object JSON body returns 400.

    :param client: Test HTTP client.
    :returns: None.
    """
    agent = await create_test_agent(client, "test-agy-elicit-nondict")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
        json=["not", "a", "dict"],
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize(
    "method, action, content, expected",
    [
        ("confirm", "accept", None, {"confirmed": True}),
        ("confirm", "decline", None, {"confirmed": False}),
        ("select", "accept", {"0": "Allow"}, {"value": "Allow"}),
        ("input", None, None, {"cancelled": True}),
    ],
)
async def test_pi_extension_ui_hook_round_trip(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    action: str | None,
    content: dict | None,
    expected: dict,
) -> None:
    forwarded = AsyncMock()
    if action is None:
        monkeypatch.setattr(sessions_route, "_PI_EXTENSION_UI_HOOK_TIMEOUT_S", 2.0)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_hooks._forward_session_change_to_runner",
        forwarded,
    )
    agent = await create_test_agent(client, "test-pi-extension-ui")
    session_id = await _create_session(client, agent["id"])
    payload = {
        "elicitation_id": "elicit_pi_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "request": {
            "id": "dialog",
            "timeout": 50 if action is None else 10000,
            "method": method,
            "title": "Continue?",
            "options": ["Allow", "Block"],
        },
    }
    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session_id}/hooks/pi-extension-ui", json=payload)
    )
    event = await drain_task
    assert event["elicitation_id"] == payload["elicitation_id"]
    assert event["params"]["phase"] == "pi_extension_ui"
    if action is not None:
        verdict = await _post_approval(
            client, session_id, event["elicitation_id"], action, content
        )
        assert verdict.status_code == 202, verdict.text
    async with asyncio.timeout(1.0):
        response = await hook_task
    assert response.status_code == 200, response.text
    assert response.json() == {"type": "extension_ui_response", "id": "dialog", **expected}
    forwarded.assert_not_awaited()


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT])
async def test_pi_extension_ui_hook_requires_edit_access(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, level: int
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    session = SqlAlchemyConversationStore(db_uri).create_conversation()
    permissions = SqlAlchemyPermissionStore(db_uri)
    user = "collaborator@example.test"
    permissions.ensure_user(user)
    permissions.grant(user, session.id, level)
    publish = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_hooks._publish_and_wait_for_harness_elicitation",
        publish,
    )
    response = await auth_client.post(
        f"/v1/sessions/{session.id}/hooks/pi-extension-ui",
        headers={"X-Forwarded-Email": user},
        json={
            "elicitation_id": "elicit_pi_cccccccccccccccccccccccccccccccc",
            "request": {"method": "confirm", "timeout": 10**12},
        },
    )
    assert response.status_code == (403 if level == LEVEL_READ else 200), response.text
    if level == LEVEL_READ:
        publish.assert_not_awaited()
    else:
        publish.assert_awaited_once()
        assert (
            publish.call_args.kwargs["timeout_s"] == sessions_route._PI_EXTENSION_UI_HOOK_TIMEOUT_S
        )


async def test_pi_extension_ui_hook_malformed_body_400(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing elicitation_id / request / unknown method are 400s."""
    agent = await create_test_agent(client, "test-pi-extension-ui-400")
    session_id = await _create_session(client, agent["id"])
    url = f"/v1/sessions/{session_id}/hooks/pi-extension-ui"

    monkeypatch.setattr(sessions_route, "_PI_EXTENSION_UI_HOOK_TIMEOUT_S", 0.01)
    missing_id = await client.post(url, json={"request": {"method": "confirm", "title": "x"}})
    assert missing_id.status_code == 400, missing_id.text

    missing_request = await client.post(
        url, json={"elicitation_id": "elicit_pi_dddddddddddddddddddddddddddddddd"}
    )
    assert missing_request.status_code == 400, missing_request.text

    unknown = await client.post(
        url,
        json={
            "elicitation_id": "elicit_pi_dddddddddddddddddddddddddddddddd",
            "request": {"method": "notify", "message": "hi"},
        },
    )
    assert unknown.status_code == 400, unknown.text

    for elicitation_id in [
        "elicit_pi_",
        "elicit_pi_x",
        "elicit_pi_" + "g" * 32,
        "elicit_pi_" + "a" * 4096,
        "elicit_codex_" + "a" * 32,
        "elicit_pi_" + "e" * 32,
    ]:
        if elicitation_id == "elicit_pi_" + "e" * 32:
            monkeypatch.setitem(
                sessions_route._harness_elicitation_owners, elicitation_id, "another_session"
            )
        response = await client.post(
            url, json={"elicitation_id": elicitation_id, "request": {"method": "confirm"}}
        )
        assert response.status_code == 400, response.text
        if elicitation_id == "elicit_pi_" + "e" * 32:
            assert sessions_route._harness_elicitation_owners[elicitation_id] == "another_session"


async def test_permission_request_hook_denies_an_unanswered_config_edit(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A Claude config-edit card nobody answers resolves to a deny instead of the
    TUI fallback, where an unattended run would park.
    """
    from omnigent.server.routes.sessions import routes_hooks

    agent = await create_test_agent(client, "test-permission-unanswered-config-edit")
    session_id = await _create_session(client, agent["id"])
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    monkeypatch.setattr(routes_hooks, "_CLAUDE_CONFIG_EDIT_CARD_TIMEOUT_S", 0.2)
    payload = await _claude_permission_payload(tool_name="Write")
    payload["tool_input"] = {"file_path": "/tmp/cwd/.claude/settings.json", "content": "{}"}

    async with asyncio.timeout(10):
        resp = await client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )

    assert resp.status_code == 200, resp.text
    output = resp.json()["hookSpecificOutput"]
    assert output["hookEventName"] == "PermissionRequest"
    assert output["decision"]["behavior"] == "deny"
    assert "nobody answered" in output["decision"]["message"]


async def test_permission_request_hook_honours_an_answered_config_edit(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person who answers a config-edit card in time gets their verdict, not a deny."""
    agent = await create_test_agent(client, "test-permission-answered-config-edit")
    session_id = await _create_session(client, agent["id"])
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    payload = await _claude_permission_payload(tool_name="Write")
    payload["tool_input"] = {"file_path": "/tmp/cwd/.claude/settings.json", "content": "{}"}

    drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
    await asyncio.sleep(0.05)
    hook_task = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=payload,
        )
    )
    event = await drain_task
    verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
    assert verdict.status_code == 202, verdict.text

    resp = await hook_task
    assert resp.status_code == 200, resp.text
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"


async def test_permission_request_hook_config_edit_deadline_spans_hook_retries(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A config-edit card's deadline runs from the prompt's first park, so the deny
    still comes when the hook's held poll is cut and it re-POSTs the same id.
    """
    import time

    from omnigent.server.routes.sessions import routes_hooks

    agent = await create_test_agent(client, "test-permission-config-edit-retries")
    session_id = await _create_session(client, agent["id"])
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)
    monkeypatch.setattr(routes_hooks, "_CLAUDE_CONFIG_EDIT_CARD_TIMEOUT_S", 3.0)
    payload = await _claude_permission_payload(tool_name="Write")
    payload["tool_input"] = {"file_path": "/tmp/cwd/.claude/settings.json", "content": "{}"}
    payload["_omnigent_elicitation_id"] = "elicit_claude_" + "d" * 32
    url = f"/v1/sessions/{session_id}/hooks/permission-request"

    # The first poll is cut before the deadline, as the hook's read cap or a gateway does.
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(2.5):
            await client.post(url, json=payload)

    started = time.monotonic()
    async with asyncio.timeout(10):
        resp = await client.post(url, json=payload)
    # The re-POST waits out what is left of the first park's 3 s, not a fresh 3 s.
    assert time.monotonic() - started < 2.0
    assert resp.status_code == 200, resp.text
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # A retry that missed the deny is denied at once.
    started = time.monotonic()
    async with asyncio.timeout(10):
        resp = await client.post(url, json=payload)
    assert time.monotonic() - started < 1.0
    assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"


async def test_permission_request_hook_gives_dot_only_paths_a_defined_outcome(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schema-valid ``file_path`` of ``"."`` or ``"./"`` parks a card, not a 500.

    The path has no components, so it names no configuration file; it must be
    treated like any other ordinary edit prompt instead of crashing the route
    (whose 5xx the native hook would retry without a verdict).
    """
    agent = await create_test_agent(client, "test-permission-dot-only-path")
    session_id = await _create_session(client, agent["id"])
    monkeypatch.delenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", raising=False)

    for path in (".", "./"):
        payload = await _claude_permission_payload(tool_name="Write")
        payload["tool_input"] = {"file_path": path, "content": "{}"}
        drain_task = asyncio.create_task(_drain_until_elicitation(session_id))
        await asyncio.sleep(0.05)
        hook_task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{session_id}/hooks/permission-request",
                json=payload,
            )
        )
        event = await drain_task
        verdict = await _post_approval(client, session_id, event["elicitation_id"], "accept")
        assert verdict.status_code == 202, verdict.text
        resp = await hook_task
        assert resp.status_code == 200, resp.text
        assert resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
