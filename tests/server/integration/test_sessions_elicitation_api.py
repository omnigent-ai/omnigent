"""
Integration tests for the elicitation REST API endpoints.

Covers the ``GET`` and ``POST`` elicitation endpoints exercised as a
standalone REST flow (no REPL, no SSE client). The companion file
``test_sessions_elicitation_resolve_url.py`` covers the round-trip
resolve path (park a real Future, resolve via URL, assert the hook
returns the correct decision). This file fills the remaining gaps:

- GET returns the correct pending-request shape (fields, types).
- POST resolve for an already-resolved elicitation is idempotent (202).
- GET after resolution returns ``status: "resolved"``.
- GET/POST against a valid session with a nonexistent elicitation id.

Uses the shared ``client`` fixture (real stores + mock LLM) and the
``_park_permission_hook`` helper from the resolve-URL module to create
real parked elicitations without duplicating the hook machinery.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.child_questions import _handoffs
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.child_questions import question_event, question_family
from tests._helpers.statements import recorded_statements
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_attribution import _bind_runner

# Re-use the hook-parking helpers from the sibling module so we don't
# duplicate the SSE-drain + PermissionRequest machinery.
from tests.server.integration.test_sessions_elicitation_resolve_url import (
    _claude_ask_user_question_payload,
    _create_session,
    _park_permission_hook,
    _park_permission_hook_on,
)
from tests.server.integration.test_sessions_permissions import auth_app as auth_app

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "source,ending",
    [
        ("claude-native", "human"),
        ("claude-sdk", "human"),
        ("claude-native", "disconnect"),
        ("claude-sdk", "relay_end"),
        ("claude-sdk", "runner_resolved"),
    ],
)
async def test_hanging_question_delivery_keeps_human_card_and_ingress_live(
    client: httpx.AsyncClient,
    db_uri: str,
    source: str,
    ending: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.child_questions import _registration_tasks
    from omnigent.server.routes._sessions import common
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    prior_router = RunnerRouter(
        registry=TunnelRegistry(), conversation_store=SqlAlchemyConversationStore(db_uri)
    )
    monkeypatch.setattr(common, "_server_runner_router", prior_router)
    gate = asyncio.Event()
    stream_finish = asyncio.Event()
    bound_agent_id = None
    if source == "claude-sdk" and ending == "human":
        agent = await create_test_agent(
            client,
            "question-family",
            executor={"type": "omnigent", "config": {"harness": source}},
        )
        bound_agent_id = agent["id"]
    async with question_family(
        db_uri, source, delivery_gate=gate, bound_agent_id=bound_agent_id
    ) as family:
        ingress: asyncio.Task[httpx.Response] | asyncio.Task[None] | None = None
        runner: httpx.AsyncClient | None = None
        registration: list[asyncio.Task[None]] = []
        try:
            with recorded_statements(db_uri, own_work_only=True) as statements:
                if source == "claude-native":
                    ingress, event = await _park_permission_hook_on(
                        family.client,
                        family.child_id,
                        family.parent_id,
                        payload=_claude_ask_user_question_payload(),
                    )
                else:
                    event = question_event(source, "Color?", ["Blue"])

                    class QuestionStream(httpx.AsyncByteStream):
                        async def __aiter__(self) -> AsyncIterator[bytes]:
                            yield f"data: {json.dumps(event)}\n\n".encode()
                            await stream_finish.wait()
                            if ending == "runner_resolved":
                                yield (
                                    b'data: {"type":"response.elicitation_resolved",'
                                    b'"elicitation_id":"question"}\n\n'
                                )
                                assert registration[0].cancelled()
                            yield b"data: [DONE]\n\n"

                    runner = httpx.AsyncClient(
                        transport=httpx.MockTransport(
                            lambda request: httpx.Response(200, stream=QuestionStream())
                        ),
                        base_url="http://example.com",
                    )
                    ingress = asyncio.create_task(
                        _relay_runner_stream_once(family.child_id, runner, family.store)
                    )
                async with asyncio.timeout(5):
                    await family.delivered.wait()
            registration = list(_registration_tasks[(family.child_id, event["elicitation_id"])])
            assert len(registration) == 1 and not registration[0].done()
            if bound_agent_id is not None:
                session_reads = [
                    sql
                    for sql in statements
                    if "FROM conversations" in sql and "conversations.id =" in sql
                ]
                agent_reads = [sql for sql in statements if "FROM agents" in sql]
                assert len(session_reads) == 2, statements
                assert len(agent_reads) == 1, statements
            elicitation_id = event["elicitation_id"]
            assert pending_elicitations.lookup(elicitation_id, conversation_id=family.child_id)
            assert pending_elicitations.lookup(elicitation_id, conversation_id=family.parent_id)
            async with asyncio.timeout(5):
                if ending == "human":
                    response = await family.client.post(
                        f"/v1/sessions/{family.child_id}/elicitations/{elicitation_id}/resolve",
                        json={"action": "decline"},
                    )
                    assert response.status_code == 202, response.text
                    # Resolution joins delivery even while the SDK relay stays open.
                    assert registration[0].cancelled()
                elif ending == "disconnect":
                    ingress.cancel()
                stream_finish.set()
                await asyncio.gather(ingress, return_exceptions=ending == "disconnect")
            assert not gate.is_set() and registration[0].cancelled()
            assert (family.child_id, elicitation_id) not in _registration_tasks
        finally:
            gate.set()
            stream_finish.set()
            if ingress is not None and not ingress.done():
                ingress.cancel()
            await asyncio.gather(
                *registration, *([ingress] if ingress else []), return_exceptions=True
            )
            if runner is not None:
                await runner.aclose()
    assert common.get_server_runner_router() is prior_router


async def test_server_shutdown_joins_question_registration(app: FastAPI, db_uri: str) -> None:
    from omnigent.runtime import session_stream
    from omnigent.server.child_questions import _registration_tasks, schedule_child_question

    gate = asyncio.Event()
    async with AsyncExitStack() as lifecycle:
        await lifecycle.enter_async_context(app.router.lifespan_context(app))
        async with question_family(db_uri, "claude-sdk", delivery_gate=gate) as family:
            event = question_event("claude-sdk", "Color?", ["Blue"])
            session_stream.publish(family.child_id, event)
            task = schedule_child_question(
                family.child_id, event, "claude-sdk", family.store, None
            )
            assert task is not None
            async with asyncio.timeout(5):
                await family.delivered.wait()
            assert not task.done()
            await lifecycle.aclose()
            assert task.cancelled() and not gate.is_set()
            assert _registration_tasks.all_values() == []
            assert (
                schedule_child_question(family.child_id, event, "claude-sdk", family.store, None)
                is None
            )


@pytest.mark.parametrize(
    "wake_state", ["disabled", "resolved", "expired", "admission_disabled", "legacy"]
)
async def test_question_wake_checks_live_server_admission(
    client: httpx.AsyncClient, app: FastAPI, db_uri: str, wake_state: str
) -> None:
    import time

    from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS
    from omnigent.runner.subagent_work import WakeOutcome, _post_subagent_wake
    from omnigent.runtime import (
        _globals,
        child_questions_stamp,
        get_caps,
        session_stream,
        set_remote_child_questions_available,
    )
    from omnigent.server import feature_flags
    from omnigent.server.schemas import ChildQuestionWake
    from omnigent.spec import FunctionPolicySpec, FunctionRef
    from tests._helpers.polling import poll_until_async
    from tests.runner.test_routing import _FakeWebSocket, _hello

    agent = await create_test_agent(
        client, "question-wake", executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    async with question_family(db_uri, "claude-sdk", bound_agent_id=agent["id"]) as family:
        await family.offer(question_event("claude-sdk", "Color?", ["Blue"]), "claude-sdk")
        handoff = _handoffs[(family.child_id, "question")]
        identity = ChildQuestionWake(
            conversation_id=family.child_id,
            elicitation_id="question",
            generation=handoff.generation,
            expires_at=handoff.deadline,
        )
        turn_starts: list[dict] = []
        attempts: list[dict] = []
        responses: list[tuple[int, str]] = []
        router = app.state.runner_router
        parent = family.store.get_conversation(family.parent_id)
        assert parent is not None
        router._registry.register(
            parent.runner_id,
            _FakeWebSocket(),
            _hello(harnesses=["claude-sdk"], capabilities=[CAP_MCP_REGISTRY, CAP_TCP_EGRESS]),
        )

        async def runner_peer(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/stream"):
                return httpx.Response(
                    200,
                    text='data: {"type":"session.heartbeat"}\n\ndata: [DONE]\n\n',
                    headers={"Content-Type": "text/event-stream"},
                )
            payload = json.loads(request.content) if request.content else {}
            if payload.get("type") == "message":
                turn_starts.append(payload)
            return httpx.Response(200, json={"queued": True})

        async def server_peer(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            attempts.append(payload)
            if len(attempts) == 1:
                if wake_state in ("disabled", "legacy"):
                    family.flags[0] = False
                elif wake_state == "resolved":
                    session_stream.publish(
                        family.child_id,
                        {"type": "response.elicitation_resolved", "elicitation_id": "question"},
                    )
                elif wake_state == "expired":
                    handoff.deadline = time.time() - 1
                return httpx.Response(429, headers={"Retry-After": "0.01"})
            feature_flags.serve_feature_flags(
                lambda: feature_flags.FeatureFlags(
                    enabled_features=frozenset({feature_flags.Feature.CHILD_QUESTIONS_TO_PARENT})
                    if family.flags[0]
                    else frozenset()
                )
            )
            try:
                response = await client.post(request.url.path, json=payload)
                responses.append((response.status_code, response.text))
                return response
            finally:
                feature_flags._serving_feature_flags = None

        caps = get_caps()
        original_policies = caps.default_policies
        if wake_state == "admission_disabled":
            caps.default_policies = [
                FunctionPolicySpec(
                    name="confirm_question_wake",
                    on=None,
                    function=FunctionRef(
                        path="omnigent.policies.function.make_fixed_action_callable",
                        arguments={"action": "ask", "on_phases": ["request"]},
                    ),
                )
            ]
        set_remote_child_questions_available(True)
        feature_flags._serving_feature_flags = None
        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(runner_peer), base_url="http://example.com"
            ) as runner,
            httpx.AsyncClient(
                transport=httpx.MockTransport(server_peer), base_url="http://example.com"
            ) as server,
        ):
            prior_runner = _globals._runner_client
            _globals._runner_client = runner
            router._clients[parent.runner_id] = runner
            wake = asyncio.create_task(
                _post_subagent_wake(
                    server,
                    family.parent_id,
                    "A child question needs an answer.",
                    eligible=child_questions_stamp,
                    question_wake=None if wake_state == "legacy" else identity,
                )
            )
            try:
                if wake_state == "admission_disabled":
                    await poll_until_async(
                        lambda: (
                            wake.done()
                            or any(
                                event.get("params", {}).get("phase") == "request"
                                for event in pending_elicitations.snapshot_for(family.parent_id)
                            )
                        ),
                        timeout_s=5,
                    )
                    [approval] = [
                        event
                        for event in pending_elicitations.snapshot_for(family.parent_id)
                        if event.get("params", {}).get("phase") == "request"
                    ]
                    family.flags[0] = False
                    response = await client.post(
                        f"/v1/sessions/{family.parent_id}/elicitations/{approval['elicitation_id']}/resolve",
                        json={"action": "accept"},
                    )
                    assert response.status_code == 202, response.text
                outcome = await asyncio.wait_for(wake, 10)
                assert child_questions_stamp() is True
                if wake_state == "legacy":
                    assert turn_starts and outcome is WakeOutcome.DELIVERED
                else:
                    assert turn_starts == []
                    assert outcome is WakeOutcome.INELIGIBLE, responses
                assert len(attempts) == 2
            finally:
                wake.cancel()
                await asyncio.gather(wake, return_exceptions=True)
                caps.default_policies = original_policies
                _globals._runner_client = prior_runner
                router._clients.pop(parent.runner_id, None)


@pytest.mark.parametrize(
    "service_enabled,live_waiter,catalog,retry_status,replace_question",
    [
        (False, True, "registered", None, False),
        (True, True, "registered", None, False),
        (False, False, "registered", None, False),
        (False, True, "spec_only", None, False),
        (False, True, "none", None, False),
        (False, True, "small_empty", None, False),
        (False, True, "large_empty", None, False),
        (False, True, "many_unrelated", None, False),
        (False, True, "selection_at_limit", None, False),
        (False, True, "selection_overflow", None, False),
        (False, True, "overflow_human_claim", None, False),
        (False, False, "registered", 503, False),
        (False, False, "registered", 200, False),
        (False, False, "registered", 200, True),
    ],
    ids=[
        "disabled_service",
        "committed",
        "tombstone_forward_failed",
        "spec_only_deselected",
        "registry_none",
        "empty_selection_small_catalogue",
        "empty_selection_large_catalogue",
        "bounded_selection_with_unrelated_labels",
        "selection_at_limit_delivers",
        "selection_overflow_human_fallback",
        "selection_overflow_preserves_human_claim",
        "hook_retry_forward_failed",
        "hook_retry_forward_committed",
        "hook_replaced_during_forward",
    ],
)
async def test_parent_native_answer_reports_committed_outcome_on_older_runner(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    service_enabled: bool,
    live_waiter: bool,
    catalog: str,
    retry_status: int | None,
    replace_question: bool,
) -> None:
    from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS
    from omnigent.mcp_selection import MCP_SELECTION_PREFIX
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.runtime import get_agent_cache, get_agent_store, get_runner_client
    from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
    from omnigent.server.session_mcp_selection import MAX_SESSION_MCP_SERVICES
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.polling import poll_until_async
    from tests._helpers.session import bundle_files
    from tests.runner.test_routing import _FakeWebSocket, _hello

    source = "codex-native" if replace_question else "claude-native"
    answer_key = "database" if replace_question else "Which database should the worker target?"
    empty_selection = catalog in ("small_empty", "large_empty")
    overflow = catalog in ("selection_overflow", "overflow_human_claim")
    extra_selections = (
        MAX_SESSION_MCP_SERVICES
        if overflow
        else MAX_SESSION_MCP_SERVICES - 1
        if catalog == "selection_at_limit"
        else 0
    )
    bundle = bundle_files(
        {
            "config.yaml": f"""spec_version: 1
name: question-agent
executor:
  type: omnigent
  config:
    harness: {source}
tools:
  tracker:
    type: mcp
    transport: registry
""".encode(),
        }
    )
    created = await client.post(
        "/v1/sessions",
        data={"metadata": "{}"},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert created.status_code == 201, created.text
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = store.get_conversation(created.json()["session_id"]).agent_id
    registry = TunnelRegistry()
    router = RunnerRouter(
        registry=registry,
        conversation_store=store,
        agent_store=get_agent_store(),
        agent_cache=get_agent_cache(),
    )
    answer_gate = asyncio.Event() if retry_status is not None else None
    async with question_family(
        db_uri,
        source,
        bound_agent_id=agent_id,
        runner_router=router,
        answer_statuses=[retry_status]
        if retry_status is not None
        else [503]
        if not live_waiter
        else [],
        answer_gate=answer_gate,
        mcp_registry=McpRegistry(
            McpRegistryConfig(
                services=[
                    McpService(
                        id="tracker",
                        title="Tracker",
                        url="https://example.com/mcp",
                        auth="none",
                        tools=["lookup"],
                    ),
                    *(
                        McpService(
                            id=f"catalogue_only_{index}",
                            title="Catalogue only",
                            url="https://example.com/mcp",
                            auth="none",
                            tools=["lookup"],
                        )
                        for index in range(1001 if catalog == "large_empty" else 0)
                    ),
                ]
                if catalog in ("registered", "many_unrelated", "selection_at_limit")
                or overflow
                or empty_selection
                else []
            ),
            None,
        )
        if catalog != "none"
        else None,
    ) as family:
        child_runner = "older-runner"
        registry.register(
            child_runner, _FakeWebSocket(), _hello(harnesses=[source], capabilities=[])
        )
        parent = store.get_conversation(family.parent_id)
        registry.register(
            parent.runner_id,
            _FakeWebSocket(),
            _hello(harnesses=[source], capabilities=[CAP_MCP_REGISTRY, CAP_TCP_EGRESS]),
        )
        store.set_runner_id(family.child_id, child_runner)
        router._clients[child_runner] = get_runner_client()
        store.set_labels(
            family.child_id,
            {
                MCP_SELECTION_PREFIX + "tracker": "1" if service_enabled else "0",
                **{
                    f"extra_{index}": "value"
                    for index in range(600 if catalog == "many_unrelated" else 128)
                },
                **{
                    MCP_SELECTION_PREFIX + f"extra_service_{index}": "0"
                    for index in range(extra_selections)
                },
            }
            if not empty_selection
            else {},
        )
        hook_path = f"/v1/sessions/{family.child_id}/hooks/permission-request"
        if replace_question:
            hook_path = f"/v1/sessions/{family.child_id}/hooks/codex-elicitation-request"
            hook_payload = {
                "id": 19,
                "method": "item/tool/requestUserInput",
                "params": {"questions": [{"id": answer_key, "question": "Database?"}]},
            }
            hook = asyncio.create_task(family.client.post(hook_path, json=hook_payload))
        else:
            hook_payload = _claude_ask_user_question_payload()
            if not live_waiter:
                hook_payload["_omnigent_elicitation_id"] = "elicit_claude_" + "1" * 32
            hook, event = await _park_permission_hook_on(
                family.client,
                family.child_id,
                family.parent_id,
                payload=hook_payload,
            )
        answering = None
        retry_hook = None
        try:
            await asyncio.wait_for(family.delivered.wait(), 5)
            if replace_question:
                pending = pending_elicitations.lookup(
                    family.deliveries[-1]["elicitation_id"], conversation_id=family.child_id
                )
                assert pending is not None
                event = pending[1]
            if not live_waiter:
                hook.cancel()
                await asyncio.gather(hook, return_exceptions=True)
            with recorded_statements(db_uri, own_work_only=True) as statements:
                if catalog == "overflow_human_claim":
                    from threading import Event

                    from sqlalchemy import event as sqlalchemy_event

                    from omnigent.server.child_questions import claim_question_resolution

                    entered, resume = Event(), Event()

                    def hold_read(_conn, _cursor, statement, *_args):
                        if "FROM conversation_labels" in statement and "LIKE" in statement:
                            entered.set()
                            assert resume.wait(10), "The test must release its selection read"

                    engine = store._conv_engine
                    sqlalchemy_event.listen(engine, "before_cursor_execute", hold_read)
                    answering = asyncio.create_task(family.answer(content={answer_key: "sqlite"}))
                    try:
                        assert await asyncio.to_thread(entered.wait, 5)
                        handoff = _handoffs[(family.child_id, event["elicitation_id"])]
                        human_verdict = {
                            "action": "accept",
                            "content": {answer_key: "postgres"},
                        }
                        assert (
                            claim_question_resolution(
                                family.child_id, event["elicitation_id"], verdict=human_verdict
                            )
                            == handoff.generation
                        )
                        resume.set()
                        result = await asyncio.wait_for(answering, 5)
                        assert handoff.state == "human"
                        assert (
                            claim_question_resolution(
                                family.child_id, event["elicitation_id"], verdict=human_verdict
                            )
                            is False
                        )
                    finally:
                        resume.set()
                        await asyncio.gather(answering, return_exceptions=True)
                        sqlalchemy_event.remove(engine, "before_cursor_execute", hold_read)
                    assert result == {"error": "delivery_failed"}
                    return
                if answer_gate is None:
                    result = await family.answer(content={answer_key: "sqlite"})
                else:
                    from omnigent.server._elicitation_registry import _harness_elicitation_registry

                    answering = asyncio.create_task(family.answer(content={answer_key: "sqlite"}))
                    await asyncio.wait_for(family.answer_started.wait(), 5)
                    old_generation = family.deliveries[-1]["generation"]
                    if replace_question:
                        family.delivered.clear()
                        hook_payload["params"]["questions"][0]["question"] = (
                            "Replacement database?"
                        )
                    retry_hook = asyncio.create_task(
                        family.client.post(hook_path, json=hook_payload)
                    )
                    await poll_until_async(
                        lambda: (
                            retry_hook.done()
                            or _harness_elicitation_registry.get(event["elicitation_id"])
                            is not None
                        ),
                        timeout_s=5,
                    )
                    assert not retry_hook.done(), retry_hook.result().json()
                    if replace_question:
                        await asyncio.wait_for(family.delivered.wait(), 5)
                        assert family.deliveries[-1]["generation"] != old_generation
                    answer_gate.set()
                    result = await asyncio.wait_for(answering, 5)
            if retry_status is None:
                label_reads = [
                    sql.translate(str.maketrans("", "", '"`[]'))
                    for sql in statements
                    if "FROM conversation_labels" in sql
                ]
                selection_reads = [sql for sql in label_reads if "key IN" not in sql]
                assert len(selection_reads) == 1, label_reads
                assert all(token in selection_reads[0] for token in ("LIMIT", "LIKE", "ESCAPE")), (
                    selection_reads
                )
            if replace_question:
                assert result == {"error": "stale"}
                assert retry_hook is not None and not retry_hook.done()
                for session_id in (family.child_id, family.parent_id):
                    pending = pending_elicitations.lookup(
                        event["elicitation_id"], conversation_id=session_id
                    )
                    assert pending is not None
                    assert (
                        pending[1]["params"]["ask_user_question"]["questions"][0]["question"]
                        == "Replacement database?"
                    )
                    assert pending[1]["params"]["assigned_parent"] == family.parent_id
                assert await family.answer(content={answer_key: "postgres"}) == {
                    "status": "answered"
                }
                response = await asyncio.wait_for(retry_hook, 5)
                assert response.status_code == 200, response.text
                assert response.json() == {"answers": {answer_key: {"answers": ["postgres"]}}}
                for session_id in (family.child_id, family.parent_id):
                    assert (
                        pending_elicitations.lookup(
                            event["elicitation_id"], conversation_id=session_id
                        )
                        is None
                    )
                return
            if retry_status == 200:
                assert result == {"status": "answered"}
                assert retry_hook is not None
                response = await asyncio.wait_for(retry_hook, 5)
                assert response.status_code == 200, response.text
                assert response.json()["hookSpecificOutput"]["decision"]["updatedInput"][
                    "answers"
                ] == {"Which database should the worker target?": "sqlite"}
                for session_id in (family.child_id, family.parent_id):
                    assert (
                        pending_elicitations.lookup(
                            event["elicitation_id"], conversation_id=session_id
                        )
                        is None
                    )
                return
            if not live_waiter or overflow:
                assert result == {"error": "delivery_failed"}
                if live_waiter:
                    assert not hook.done()
                assert _handoffs[(family.child_id, event["elicitation_id"])].state == "unavailable"
                pending = pending_elicitations.lookup(
                    event["elicitation_id"], conversation_id=family.child_id
                )
                assert pending is not None and "assigned_parent" not in pending[1]["params"]
                response = await family.client.post(
                    f"/v1/sessions/{family.child_id}/elicitations/{event['elicitation_id']}/resolve",
                    json={
                        "action": "accept",
                        "content": {"Which database should the worker target?": "postgres"},
                    },
                )
                assert response.status_code == 202, response.text
                reparked = await asyncio.wait_for(
                    hook
                    if live_waiter
                    else retry_hook
                    if retry_hook is not None
                    else family.client.post(
                        f"/v1/sessions/{family.child_id}/hooks/permission-request",
                        json=hook_payload,
                    ),
                    5,
                )
                assert reparked.status_code == 200, reparked.text
                decision = reparked.json()["hookSpecificOutput"]["decision"]
                assert decision["updatedInput"]["answers"] == {
                    "Which database should the worker target?": "postgres"
                }
                assert family.answer_deliveries[-1]["data"]["content"] == {
                    "Which database should the worker target?": "postgres"
                }
                for session_id in (family.child_id, family.parent_id):
                    assert (
                        pending_elicitations.lookup(
                            event["elicitation_id"], conversation_id=session_id
                        )
                        is None
                    )
                return
            assert result == {"status": "answered"}
            response = await asyncio.wait_for(hook, 5)
            decision = response.json()["hookSpecificOutput"]["decision"]
            assert decision["updatedInput"]["answers"] == {
                "Which database should the worker target?": "sqlite"
            }
            assert len(family.answer_deliveries) == (
                0 if service_enabled or empty_selection else 1
            )
            assert (
                pending_elicitations.lookup(
                    event["elicitation_id"], conversation_id=family.child_id
                )
                is None
            )
            conversation_reads = [sql for sql in statements if "FROM conversations" in sql]
            label_reads = [sql for sql in statements if "FROM conversation_labels" in sql]
            agent_reads = [sql for sql in statements if "FROM agents" in sql]
            assert len(label_reads) == 2, label_reads
            if empty_selection:
                assert sum(sql.lstrip().upper().startswith("SELECT") for sql in statements) == 7, (
                    statements
                )
            assert len(agent_reads) == 1, agent_reads
            assert len(conversation_reads) == 2, conversation_reads
            assert (
                sum(
                    "conversations.id =" in sql.translate(str.maketrans("", "", '"`[]'))
                    for sql in conversation_reads
                )
                == 2
            ), conversation_reads
            assert (
                sum(
                    "key IN" not in sql.translate(str.maketrans("", "", '"`[]'))
                    for sql in label_reads
                )
                == 1
            ), label_reads
        finally:
            if answer_gate is not None:
                answer_gate.set()
            for task in (answering, retry_hook):
                if task is not None:
                    task.cancel()
            await asyncio.gather(
                *(task for task in (answering, retry_hook) if task is not None),
                return_exceptions=True,
            )
            hook.cancel()
            await asyncio.gather(hook, return_exceptions=True)
            router._clients.clear()


@pytest.mark.parametrize("chunked", [False, True], ids=["content_length", "chunked"])
async def test_child_question_answer_bounds_body_before_decoding(
    db_uri: str, chunked: bool
) -> None:
    from omnigent.server.routes.sessions.routes_elicitations import CHILD_QUESTION_ANSWER_MAX_BYTES

    async with question_family(db_uri, "claude-native") as family:
        await family.offer(question_event("claude-native", "Color?", ["Blue"]), "claude-native")
        oversized_invalid_json = b'{"content":"' + b"x" * CHILD_QUESTION_ANSWER_MAX_BYTES

        async def upload() -> AsyncIterator[bytes]:
            yield oversized_invalid_json[:16000]
            yield oversized_invalid_json[16000:]
            raise AssertionError("The body guard must stop reading when the budget is exhausted")

        response = await family.client.post(
            f"/v1/sessions/{family.parent_id}/child-question-answer",
            content=upload() if chunked else oversized_invalid_json,
            headers={"Content-Type": "application/json"},
        )
        # Invalid JSON would be 422 if FastAPI decoded it before the byte guard.
        assert response.status_code == 413, response.text
        assert pending_elicitations.lookup("question", conversation_id=family.child_id)
        assert await family.answer() == {"status": "answered"}


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize(
    "caller,status",
    [("unauthenticated", 401), ("token_only", 403), ("sibling", 403), ("parent", 200)],
)
async def test_child_question_answer_requires_authenticated_direct_parent(
    auth_client: httpx.AsyncClient, db_uri: str, caller: str, status: int, enabled: bool
) -> None:
    async with (
        question_family(db_uri, "claude-native") as family,
        AsyncExitStack() as cleanup,
    ):
        SqlAlchemyPermissionStore(db_uri).grant("owner@example.com", family.parent_id, LEVEL_OWNER)
        hook: asyncio.Task[httpx.Response] | None = None
        if caller == "parent" and enabled:
            payload = _claude_ask_user_question_payload()
            payload["tool_input"]["questions"][0]["question"] = "Color?"
            hook, _ = await _park_permission_hook_on(
                family.client, family.child_id, family.parent_id, payload=payload
            )

            async def close_hook() -> None:
                assert hook is not None
                hook.cancel()
                await asyncio.gather(hook, return_exceptions=True)

            cleanup.push_async_callback(close_hook)
            await asyncio.wait_for(family.delivered.wait(), 5)
        else:
            await family.offer(
                question_event("claude-native", "Color?", ["Blue"]), "claude-native"
            )
        delivery = family.deliveries[-1]
        handoff = _handoffs[(family.child_id, delivery["elicitation_id"])]
        caller_id = family.parent_id
        if caller == "sibling":
            caller_id = family.store.create_conversation(
                kind="sub_agent", parent_conversation_id=family.parent_id, title="worker:sibling"
            ).id
        family.store.clear_runner_id(caller_id)
        headers = {
            "X-Forwarded-Email": "owner@example.com",
            **_bind_runner(db_uri, caller_id),
            ORCHESTRATION_SOURCE_HEADER: caller_id,
        }
        if caller == "unauthenticated":
            headers = {}
        elif caller == "token_only":
            headers.pop(ORCHESTRATION_SOURCE_HEADER)
        family.flags[0] = enabled
        if caller == "parent":
            for session_id in (family.parent_id, family.child_id):
                family.store.set_labels(
                    session_id, {f"extra_{index}": "value" for index in range(128)}
                )
        with recorded_statements(db_uri, own_work_only=True) as statements:
            response = await auth_client.post(
                f"/v1/sessions/{caller_id}/child-question-answer",
                headers=headers,
                json={
                    "conversation_id": family.child_id,
                    "elicitation_id": delivery["elicitation_id"],
                    "generation": delivery["generation"],
                    "action": "answer",
                    "content": {"Color?": "Blue"},
                },
            )
        if caller == "parent":
            conversation_reads = [sql for sql in statements if "FROM conversations" in sql]
            label_reads = [sql for sql in statements if "FROM conversation_labels" in sql]
            assert len(conversation_reads) <= 3, conversation_reads
            assert label_reads and all(
                "key IN" in sql.translate(str.maketrans("", "", '"`[]')) for sql in label_reads
            ), label_reads
        assert response.status_code == status, response.text
        pending = pending_elicitations.lookup(
            delivery["elicitation_id"], conversation_id=family.child_id
        )
        if status != 200:
            assert handoff.state == "active"
            assert pending is not None and "assigned_parent" in pending[1]["params"]
        elif enabled:
            assert response.json() == {"status": "answered"}
            assert pending is None
            assert hook is not None
            result = await asyncio.wait_for(hook, 5)
            assert result.json()["hookSpecificOutput"]["decision"]["updatedInput"]["answers"] == {
                "Color?": "Blue"
            }
        else:
            assert response.json() == {"error": "disabled"}
            assert handoff.state == "disabled"
            assert pending is not None and "assigned_parent" not in pending[1]["params"]


# ── GET /sessions/{id}/elicitations/{eid} ────────────────


async def test_get_pending_elicitation_shape(client: httpx.AsyncClient) -> None:
    """
    GET on a pending elicitation returns status "pending" with the
    expected top-level keys and correct types.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-get-pending-shape")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    try:
        resp = await client.get(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}",
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()

        # Shape assertions: every expected key present with correct type.
        assert data["status"] == "pending"
        assert isinstance(data["message"], str) and data["message"]
        assert isinstance(data["phase"], str)
        assert isinstance(data["policy_name"], str)
        assert isinstance(data["content_preview"], str)

        # Clean up: resolve so the hook doesn't leak.
        await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "decline"},
        )
        async with asyncio.timeout(5):
            _ = await hook_task
    finally:
        if not hook_task.done():
            hook_task.cancel()
            await asyncio.gather(hook_task, return_exceptions=True)
        pending_elicitations.reset_for_tests()


async def test_get_nonexistent_elicitation_on_valid_session(
    client: httpx.AsyncClient,
) -> None:
    """
    GET with a valid session but unknown elicitation id returns
    ``status: "resolved"`` (not 404), since the elicitation may have
    been resolved before the page loaded.
    """
    agent = await create_test_agent(client, "test-get-nonexistent-eid")
    session_id = await _create_session(client, agent["id"])

    resp = await client.get(
        f"/v1/sessions/{session_id}/elicitations/elicit_does_not_exist",
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "resolved"
    # Resolved responses must NOT leak pending-only fields.
    assert "message" not in data
    assert "phase" not in data
    assert "policy_name" not in data


async def test_get_nonexistent_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    """
    GET against a session that does not exist returns 404.
    """
    resp = await client.get(
        "/v1/sessions/conv_no_such_session/elicitations/elicit_irrelevant",
    )
    assert resp.status_code == 404, resp.text


async def test_get_after_resolution_returns_resolved(
    client: httpx.AsyncClient,
) -> None:
    """
    After resolving an elicitation, GET returns ``status: "resolved"``.

    Parks a real elicitation, resolves it, then asserts the GET
    endpoint no longer reports it as pending.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-get-after-resolve")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    try:
        # Resolve it.
        verdict = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert verdict.status_code == 202, verdict.text
        async with asyncio.timeout(5):
            _ = await hook_task

        # GET should now show resolved.
        resp = await client.get(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}",
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "resolved"
    finally:
        if not hook_task.done():
            hook_task.cancel()
            await asyncio.gather(hook_task, return_exceptions=True)
        pending_elicitations.reset_for_tests()


# ── POST /sessions/{id}/elicitations/{eid}/resolve ───────


async def test_post_resolve_nonexistent_session_returns_404(
    client: httpx.AsyncClient,
) -> None:
    """
    POST resolve against a nonexistent session returns 404.
    """
    resp = await client.post(
        "/v1/sessions/conv_no_such_session/elicitations/elicit_irrelevant/resolve",
        json={"action": "accept"},
    )
    assert resp.status_code == 404, resp.text


async def test_post_resolve_already_resolved_is_idempotent(
    client: httpx.AsyncClient,
) -> None:
    """
    Resolving an already-resolved elicitation returns 202 (no-op).

    The ``_resolve_elicitation`` helper skips a done Future gracefully,
    so a double-submit from the UI must not error.
    """
    from omnigent.runtime import pending_elicitations

    agent = await create_test_agent(client, "test-double-resolve")
    session_id = await _create_session(client, agent["id"])
    hook_task, elicitation_id = await _park_permission_hook(client, session_id)

    try:
        # First resolve — actually wakes the hook.
        first = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
        assert first.status_code == 202, first.text
        async with asyncio.timeout(5):
            _ = await hook_task

        # Second resolve — the Future is already done; should still 202.
        second = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "decline"},
        )
        assert second.status_code == 202, second.text
        assert second.json() == {"queued": False}
    finally:
        if not hook_task.done():
            hook_task.cancel()
            await asyncio.gather(hook_task, return_exceptions=True)
        pending_elicitations.reset_for_tests()


async def test_post_resolve_nonexistent_elicitation_on_valid_session(
    client: httpx.AsyncClient,
) -> None:
    """
    POST resolve with a valid session but unknown elicitation id
    returns 202 (idempotent no-op) — the elicitation may have already
    been resolved by timeout or another tab.
    """
    agent = await create_test_agent(client, "test-resolve-unknown-eid")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/elicitations/elicit_does_not_exist/resolve",
        json={"action": "accept"},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"queued": False}


async def test_post_resolve_invalid_action_returns_422(
    client: httpx.AsyncClient,
) -> None:
    """
    A body with an invalid ``action`` value is rejected with 422
    before any resolution logic runs.
    """
    agent = await create_test_agent(client, "test-resolve-bad-action")
    session_id = await _create_session(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/elicitations/elicit_whatever/resolve",
        json={"action": "yolo"},
    )
    assert resp.status_code == 422, resp.text
