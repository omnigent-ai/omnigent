"""Tests for ``_evaluate_policy_via_omnigent`` fail-open / fail-closed.

The runner proxies harness policy-evaluation requests to the Omnigent
server and posts the verdict back to the harness. When that round-trip
errors or returns non-200 the default verdict must be *phase-aware*:

- LLM_REQUEST / LLM_RESPONSE fail OPEN (a transient outage must not hang
  the turn — those gates are advisory).
- TOOL_CALL fails CLOSED — for connector-native MCP tools the harness
  ``can_use_tool`` callback that consumes this verdict is the only
  enforcement point, so an unevaluable policy must block the call.
- TOOL_RESULT fails OPEN: the tool has already executed by then, so
  denying only blocks an already-incurred side effect.

A 429 is not such a failure: the server did not evaluate the request, so the
runner sends the check again once the limit allows, and falls back to the
phase default only when the limit outlasts its budget.

Verdict *delivery* failures must also be attributed by cause: a dead
harness channel is an upstream disconnect/teardown consequence logged at
WARNING with a structured reason, while a live harness rejecting the
verdict (non-2xx) or an unexpected error stays an ERROR naming the mode.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest

from omnigent.policies.types import LLM_POLICY_ALLOW_HEADER
from omnigent.runner import policy_proxy
from omnigent.runner.policy_proxy import (
    _evaluate_policy_via_omnigent,
)
from omnigent.util import http_retry
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.runner.conftest import _build_native_app, _runner_client

_RUNNER_LOGGER = "omnigent.runner.app"


@pytest.mark.parametrize(
    "state,role,expected",
    [
        ("resolved", "role", True),
        ("resolved", None, False),
        ("disabled", "role", False),
        ("unread", "role", False),
    ],
)
def test_session_automation_hint_follows_launch_state(state, role, expected, db_uri):
    from omnigent.automation_permissions import FACTORY_ROLE_AUTOMATION_KEY
    from omnigent.runner.session_init_protocol import (
        LaunchWindowState,
        SessionInitLaunch,
        build_runner_session_init_payload,
        with_launch_window,
    )
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id="abcdef0123456789abcdef0123456789",
        labels={PROJECT_IDENTITY_LABEL_KEY: role} if role else {},
    )
    payload = build_runner_session_init_payload(
        session, server_version="test", suppress_recovery_turn=True
    )
    payload[FACTORY_ROLE_AUTOMATION_KEY] = True
    init = with_launch_window(payload, SessionInitLaunch(state=LaunchWindowState(state)))
    assert init.get(FACTORY_ROLE_AUTOMATION_KEY, False) is expected


@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "background"])
async def test_session_automation_hint_survives_dispatch_origins(stream, db_uri):
    import json
    from dataclasses import replace

    from omnigent.automation_permissions import (
        FACTORY_ROLE_AUTOMATION_HEADER,
        FACTORY_ROLE_AUTOMATION_KEY,
    )
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.runner.session_init_protocol import build_runner_session_init_payload
    from omnigent.server.routes._sessions.orchestration import (
        _dispatch_session_event_to_runner_impl,
    )
    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests._helpers.polling import poll_until_async
    from tests._helpers.statements import recorded_statements
    from tests.runner.conftest import _build_app_with_mcp_tool, _runner_client, _sse

    conversations = SqlAlchemyConversationStore(db_uri)
    app, _manager, harness, server = _build_app_with_mcp_tool("sys_scheduled_task_create")
    flag = {"enabled": False}
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: flag["enabled"],
        may_be_enabled=lambda: flag["enabled"],
        access_provider=SqlProjectShareProvider(db_uri),
        register_session_delete_hook=False,
    )
    project = SqlAlchemyProjectStore(db_uri).create(
        "0123456789abcdef0123456789abcdef", "Automation project", "owner@example.com"
    )
    session = conversations.create_conversation(
        agent_id="abcdef0123456789abcdef0123456789",
        project_id=project.id,
        harness_override="openai-agents",
        labels={PROJECT_IDENTITY_LABEL_KEY: "role"},
    )
    session_id = session.id
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "Next turn"}],
            FACTORY_ROLE_AUTOMATION_KEY: True,
        },
    )
    native_event = event.model_copy(
        update={
            "data": {
                key: value
                for key, value in event.data.items()
                if key != FACTORY_ROLE_AUTOMATION_KEY
            }
        }
    )
    dispatch_args = {
        "agent_name": "test-agent",
        "file_store": None,
        "artifact_store": None,
        "factory": factory,
        "user_authored": True,
    }
    harness._sse_frames = [
        _sse(
            {
                "type": "policy_evaluation.requested",
                "evaluation_id": "automation",
                "phase": "PHASE_TOOL_CALL",
                "data": {"name": "sys_scheduled_task_create", "arguments": {}},
            }
        ),
        _sse(
            {"type": "response.completed", "response": {"id": "response", "status": "completed"}}
        ),
    ]
    policy_sources, native_events = [], []

    async def receive(request):
        if request.url.path.endswith("/policies/evaluate"):
            policy_sources.append(request.headers.get("X-Omnigent-Orchestration-Source"))
            return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})
        native_events.append(json.loads(request.content))
        return httpx.Response(200, json={})

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(receive), base_url="https://example.com"
        ) as wire:
            server.post = wire.post
            async with _runner_client(app) as client:
                if stream:
                    client.params = {"stream": "true"}
                created = await client.post(
                    "/v1/sessions",
                    json=build_runner_session_init_payload(
                        session, server_version="test", suppress_recovery_turn=True
                    ),
                )
                assert created.status_code == 201, created.text
                for index, (enabled, role) in enumerate(
                    ((False, True), (True, True), (True, True), (False, True), (True, False))
                ):
                    if not role:
                        conversations.delete_label(session_id, PROJECT_IDENTITY_LABEL_KEY)
                        session = replace(session, labels={})
                    flag["enabled"] = enabled
                    if enabled:
                        factory.settings.update(
                            project.id,
                            actor_user_id="owner@example.com",
                            changes={"enabled": True},
                        )
                    loaded = factory.session_events_project(project.id) if index == 2 else None
                    with recorded_statements(db_uri) as statements:
                        await _dispatch_session_event_to_runner_impl(
                            session_id,
                            session,
                            event,
                            conversations,
                            client,
                            agent_revision=str(index),
                            factory_project=loaded,
                            **dispatch_args,
                        )
                        await poll_until_async(
                            lambda: session_id not in app.state.active_turns, timeout_s=5
                        )
                    expected = enabled and role
                    await _dispatch_session_event_to_runner_impl(
                        session_id,
                        replace(session, harness_override="claude-native"),
                        native_event,
                        conversations,
                        wire,
                        native_terminal_ready=True,
                        **dispatch_args,
                    )
                    assert native_events[-1].get(FACTORY_ROLE_AUTOMATION_KEY, False) is expected
                    assert policy_sources[-1] == (session_id if expected else None)
                    assert harness.posted_headers[-1].get(FACTORY_ROLE_AUTOMATION_HEADER) == (
                        "true" if expected else None
                    )
                    assert harness.patched_events[-1]["action"] == "POLICY_ACTION_ALLOW"
                    authority = [
                        s
                        for s in statements
                        if "FROM projects" in s or "FROM project_identities" in s
                    ]
                    assert len(authority) == (2 if expected and loaded is None else 0), authority
                    if index == 1:
                        # Reactivation isolates the explicit revocation check.
                        legacy = await client.post(
                            f"/v1/sessions/{session_id}/events",
                            json={
                                "type": "message",
                                "role": "user",
                                "agent_id": session.agent_id,
                                "content": [{"type": "input_text", "text": "legacy turn"}],
                            },
                        )
                        assert legacy.status_code == (200 if stream else 202), legacy.text
                        await poll_until_async(
                            lambda: session_id not in app.state.active_turns, timeout_s=5
                        )
                        assert policy_sources[-1] is None
                        assert FACTORY_ROLE_AUTOMATION_HEADER not in harness.posted_headers[-1]
    finally:
        factory.close()


class _RaisingServerClient:
    """Server client whose ``/policies/evaluate`` POST always errors."""

    async def post(
        self,
        _url: str,
        *,
        json: dict[str, Any],
        timeout: float,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        raise httpx.ConnectError("AP unreachable")


class _StatusServerClient:
    """Server client returning a fixed status (and optional JSON body)."""

    def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
        self._status = status
        self._body = body or {}

    async def post(
        self,
        _url: str,
        *,
        json: dict[str, Any],
        timeout: float,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return httpx.Response(self._status, json=self._body)


class _CapturingHarnessClient:
    """Harness client that records the verdict body posted back."""

    def __init__(self) -> None:
        self.posted: list[dict[str, Any]] = []

    async def post(self, _url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.posted.append(json)
        return httpx.Response(200, json={})


async def _run(server_client: Any, phase: str) -> dict[str, Any]:
    """Drive the proxy once and return the verdict body posted to the harness.

    :param server_client: Stub Omnigent-server client.
    :param phase: Proto phase string, e.g. ``"PHASE_TOOL_CALL"``.
    :returns: The single ``policy_verdict`` body the harness received.
    """
    harness = _CapturingHarnessClient()
    await _evaluate_policy_via_omnigent(
        server_client=server_client,
        harness_client=harness,
        conversation_id="conv_test",
        evaluation_id="poleval_test",
        phase=phase,
        data={"name": "mcp__github__merge_pull_request", "arguments": {}},
    )
    assert len(harness.posted) == 1, "exactly one verdict must be delivered"
    return harness.posted[0]


async def test_tool_call_error_fails_closed() -> None:
    """A round-trip error on the TOOL_CALL phase yields a DENY verdict."""
    verdict = await _run(_RaisingServerClient(), "PHASE_TOOL_CALL")
    assert verdict["action"] == "POLICY_ACTION_DENY", verdict
    assert verdict.get("reason"), "fail-closed verdict should carry a reason"


async def test_tool_call_non_200_fails_closed() -> None:
    """A non-200 from the server on the TOOL_CALL phase yields a DENY verdict."""
    verdict = await _run(_StatusServerClient(500), "PHASE_TOOL_CALL")
    assert verdict["action"] == "POLICY_ACTION_DENY", verdict


@pytest.mark.parametrize("phase", ["PHASE_LLM_REQUEST", "PHASE_LLM_RESPONSE", "PHASE_TOOL_RESULT"])
async def test_non_tool_call_phase_error_fails_open(phase: str) -> None:
    """Fail-open is preserved off the TOOL_CALL phase: an error yields ALLOW.

    LLM phases are advisory; TOOL_RESULT fails open too because the tool
    has already executed by then, so denying would only block an
    already-incurred side effect (maintainer design decision — see PR
    review thread).
    """
    verdict = await _run(_RaisingServerClient(), phase)
    assert verdict["action"] == "POLICY_ACTION_ALLOW", verdict


async def test_success_verdict_is_passed_through_unchanged() -> None:
    """A 200 response is honored verbatim — the default never overrides it."""
    server = _StatusServerClient(200, {"result": "POLICY_ACTION_ALLOW", "reason": None})
    verdict = await _run(server, "PHASE_TOOL_CALL")
    assert verdict["action"] == "POLICY_ACTION_ALLOW", verdict


async def test_success_deny_verdict_passed_through() -> None:
    """A real DENY from the server is delivered as-is with its reason."""
    server = _StatusServerClient(200, {"result": "POLICY_ACTION_DENY", "reason": "blocked"})
    verdict = await _run(server, "PHASE_TOOL_CALL")
    assert verdict["action"] == "POLICY_ACTION_DENY", verdict
    assert verdict["reason"] == "blocked"


async def test_llm_phases_skip_the_server_only_inside_the_allow_window() -> None:
    """Inside the server-granted window only LLM phases allow without asking the server."""
    server = _StatusServerClient(200, {"result": "POLICY_ACTION_DENY", "reason": "blocked"})
    policy_proxy.set_llm_policy_allow_window("conv_test", "30")
    try:
        assert (await _run(server, "PHASE_LLM_REQUEST"))["action"] == "POLICY_ACTION_ALLOW"
        assert (await _run(server, "PHASE_LLM_RESPONSE"))["action"] == "POLICY_ACTION_ALLOW"
        assert (await _run(server, "PHASE_TOOL_CALL"))["action"] == "POLICY_ACTION_DENY"
        policy_proxy.clear_llm_policy_allow_windows()
        assert (await _run(server, "PHASE_LLM_REQUEST"))["action"] == "POLICY_ACTION_DENY"
        policy_proxy.set_llm_policy_allow_window("conv_test", "30")
        policy_proxy.set_llm_policy_allow_window("conv_test", None)
        assert (await _run(server, "PHASE_LLM_REQUEST"))["action"] == "POLICY_ACTION_DENY"
    finally:
        policy_proxy.clear_llm_policy_allow_windows()


async def test_allow_window_opens_only_from_the_server_header_when_a_message_arrives() -> None:
    """A forged body field opens nothing, and a buffered turn's dispatch never reopens it."""
    gate = asyncio.Event()
    app, _pm, harness = _build_native_app(gate)
    session_id = "conv_allow_window"

    async def post(text: str, headers: dict[str, str]) -> None:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            headers=headers,
            json={
                "type": "message",
                "role": "user",
                "agent_id": "agent",
                "content": [{"type": "input_text", "text": text}],
                "llm_policy_allow_seconds": 300,
            },
        )
        assert response.status_code == 202, response.text

    try:
        async with _runner_client(app) as client:
            try:
                await post("first", {})
                assert session_id not in policy_proxy._llm_policy_allow_until
                await poll_until_async(lambda: bool(harness.posted_bodies), timeout_s=budget(5))
                await post("second", {LLM_POLICY_ALLOW_HEADER: "30"})
                assert session_id in policy_proxy._llm_policy_allow_until
                policy_proxy.clear_llm_policy_allow_windows()
            finally:
                gate.set()
            await poll_until_async(
                lambda: len(harness.posted_bodies) == 2 and not app.state.active_turns,
                timeout_s=budget(5),
            )
        assert session_id not in policy_proxy._llm_policy_allow_until
    finally:
        policy_proxy.clear_llm_policy_allow_windows()


# ── Rate limits ──────────────────────────────────────────────────────────


class _ScriptedServerClient:
    """Server client answering each evaluate POST from a script; the last answer repeats."""

    def __init__(self, *responses: httpx.Response) -> None:
        self._responses = list(responses)
        self.posts = 0

    async def post(
        self,
        _url: str,
        *,
        json: dict[str, Any],
        timeout: Any,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        self.posts += 1
        return self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]


def _rate_limited(retry_after_s: int) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": str(retry_after_s)}, json={})


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the rate-limit waits on a fake clock that each wait advances."""
    now = [1000.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(http_retry, "_sleep", sleep)
    monkeypatch.setattr(http_retry, "_clock", lambda: now[0])
    return slept


async def test_a_rate_limited_check_is_sent_again_and_its_verdict_applies(
    waits: list[float],
) -> None:
    """A 429 isn't a verdict: the check waits out the limit, and the server's DENY applies.

    LLM_REQUEST fails open, so treating the 429 as a failure would let the model request
    through without the check.
    """
    denied = httpx.Response(200, json={"result": "POLICY_ACTION_DENY", "reason": "PII"})
    server = _ScriptedServerClient(_rate_limited(2), _rate_limited(2), denied)
    verdict = await _run(server, "PHASE_LLM_REQUEST")
    assert verdict["action"] == "POLICY_ACTION_DENY", verdict
    assert verdict["reason"] == "PII"
    assert server.posts == 3
    assert len(waits) == 2 and min(waits) >= 2.0, f"each wait honors Retry-After: {waits}"


@pytest.mark.parametrize(
    ("phase", "expected_action"),
    [("PHASE_TOOL_CALL", "POLICY_ACTION_DENY"), ("PHASE_LLM_REQUEST", "POLICY_ACTION_ALLOW")],
)
async def test_a_limit_that_outlasts_the_budget_falls_back_as_a_rate_limit(
    waits: list[float], caplog: pytest.LogCaptureFixture, phase: str, expected_action: str
) -> None:
    """Past the budget the phase default applies, reported as a rate limit, not a verdict."""
    server = _ScriptedServerClient(_rate_limited(5))
    with caplog.at_level(logging.WARNING, logger=_RUNNER_LOGGER):
        verdict = await _run(server, phase)
    assert verdict["action"] == expected_action, verdict
    if expected_action == "POLICY_ACTION_DENY":
        assert "rate limited" in verdict["reason"], verdict
    # The last send goes out as the budget ends, so the waits add up to at most the budget.
    assert server.posts > 2 and sum(waits) <= policy_proxy._RATE_LIMIT_BUDGET_S + 1e-6, waits
    assert any(
        getattr(record, "policy_fallback_reason", None) == "rate_limited"
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


# ── ExecutorAdapter._stable_policy_evaluator fail-closed ──────────────────


@pytest.mark.parametrize(
    ("phase", "expected_action"),
    [
        ("PHASE_TOOL_CALL", "POLICY_ACTION_DENY"),
        ("PHASE_LLM_REQUEST", "POLICY_ACTION_ALLOW"),
        ("PHASE_LLM_RESPONSE", "POLICY_ACTION_ALLOW"),
        ("PHASE_TOOL_RESULT", "POLICY_ACTION_ALLOW"),
    ],
)
async def test_missing_context_tool_call_fails_closed(phase: str, expected_action: str) -> None:
    """No active turn context defaults TOOL_CALL to DENY, advisory phases to ALLOW."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    adapter = ExecutorAdapter(executor_factory=lambda: None)  # type: ignore[arg-type,return-value]
    # No turn is active: _current_ctx is None.
    assert adapter._current_ctx is None
    verdict = await adapter._stable_policy_evaluator(phase, {})
    assert verdict.action == expected_action, (phase, verdict)
    if expected_action == "POLICY_ACTION_DENY":
        assert verdict.reason, "fail-closed verdict should carry a reason"


# ── verdict-delivery failure attribution ────────────────────────────────────


class _DeadChannelHarnessClient:
    """Harness client whose channel is dead: every POST raises a transport error."""

    def __init__(self) -> None:
        self.attempts = 0

    async def post(self, _url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.attempts += 1
        raise httpx.ConnectError("harness subprocess gone")


class _RejectingHarnessClient:
    """Live harness client that refuses the verdict with a fixed non-2xx status."""

    def __init__(self, status: int) -> None:
        self._status = status
        self.attempts = 0

    async def post(self, _url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.attempts += 1
        return httpx.Response(self._status, json={})


class _ExplodingHarnessClient:
    """Harness client that fails delivery with a non-transport error."""

    def __init__(self) -> None:
        self.attempts = 0

    async def post(self, _url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.attempts += 1
        raise ValueError("malformed event body")


async def _run_delivery(harness: Any) -> list[str]:
    """Drive one evaluation whose verdict delivery uses *harness*.

    :param harness: Stub harness client controlling how delivery fails.
    :returns: Conversation ids passed to ``on_delivery_failure``.
    """
    failures: list[str] = []

    async def _on_delivery_failure(conv_id: str) -> None:
        failures.append(conv_id)

    await _evaluate_policy_via_omnigent(
        server_client=_StatusServerClient(200, {"result": "POLICY_ACTION_ALLOW"}),  # type: ignore[arg-type]
        harness_client=harness,
        conversation_id="conv_test",
        evaluation_id="poleval_test",
        phase="PHASE_LLM_REQUEST",
        data={},
        on_delivery_failure=_on_delivery_failure,
    )
    return failures


async def test_dead_channel_delivery_is_attributed_warning_not_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A dead harness channel is an upstream/teardown consequence, not a defect.

    Delivery still retries once and still signals desync recovery, but the
    wrap-up record must be a WARNING carrying a structured reason — never an
    ERROR-level "delivery unacknowledged" record.
    """
    harness = _DeadChannelHarnessClient()
    with caplog.at_level(logging.WARNING, logger=_RUNNER_LOGGER):
        failures = await _run_delivery(harness)

    assert harness.attempts == 2, "dead-channel delivery must retry exactly once"
    assert failures == ["conv_test"], "desync recovery must still be signaled"

    records = [r for r in caplog.records if r.name == _RUNNER_LOGGER]
    errors = [r for r in records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]

    wrapups = [r for r in records if "undeliverable after retry" in r.getMessage()]
    assert len(wrapups) == 1, [r.getMessage() for r in records]
    assert wrapups[0].levelno == logging.WARNING
    assert "harness channel is dead" in wrapups[0].getMessage()
    assert (
        getattr(wrapups[0], "delivery_failure_reason", None) == "verdict_delivery_channel_dead"
    ), "wrap-up must carry a structured delivery-failure reason"


async def test_live_harness_rejection_stays_error_naming_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A live harness refusing the verdict is a potential defect: ERROR, with the status."""
    harness = _RejectingHarnessClient(500)
    with caplog.at_level(logging.WARNING, logger=_RUNNER_LOGGER):
        failures = await _run_delivery(harness)

    assert harness.attempts == 2, "non-2xx delivery must retry exactly once"
    assert failures == ["conv_test"]

    errors = [r for r in caplog.records if r.name == _RUNNER_LOGGER and r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "delivery unacknowledged (http_500)" in errors[0].getMessage()
    assert getattr(errors[0], "delivery_failure_reason", None) == "http_500"


async def test_unexpected_delivery_error_stays_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-transport delivery failure keeps its ERROR, attributed as unexpected."""
    harness = _ExplodingHarnessClient()
    with caplog.at_level(logging.WARNING, logger=_RUNNER_LOGGER):
        failures = await _run_delivery(harness)

    assert harness.attempts == 1, "unexpected errors must not be retried"
    assert failures == ["conv_test"]

    errors = [r for r in caplog.records if r.name == _RUNNER_LOGGER and r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "delivery unacknowledged (unexpected)" in errors[0].getMessage()
    assert getattr(errors[0], "delivery_failure_reason", None) == "unexpected"
