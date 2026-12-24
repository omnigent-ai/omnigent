"""Real question routes and stores with a controllable runner HTTP boundary."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import _globals, pending_elicitations, session_stream
from omnigent.server import child_questions, feature_flags
from omnigent.server._elicitation_registry import reset_for_tests
from omnigent.server.mcp_registry import McpRegistry
from omnigent.server.routes._sessions.common import (
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes.sessions.routes_elicitations import register_elicitations_routes
from omnigent.server.routes.sessions.routes_hooks import register_hooks_routes
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def question_event(source: str, question: str, choices: list[str]) -> dict[str, Any]:
    """Build caller-selected question data for lifecycle and authority scenarios."""
    params = {
        "mode": "form",
        "phase": "pre_tool_use",
        "policy_name": f"{source.replace('-', '_')}_permission",
        "tool_name": "AskUserQuestion",
        "message": question,
        "ask_user_question": {
            "questions": [
                {"question": question, "options": [{"label": choice} for choice in choices]}
            ]
        },
    }
    if source == "codex-native":
        params.update(phase="codex_request_user_input", codex_method="item/tool/requestUserInput")
        params["ask_user_question"]["questions"][0]["id"] = "color"
    return {"type": "response.elicitation_request", "elicitation_id": "question", "params": params}


@dataclass
class QuestionFamily:
    store: SqlAlchemyConversationStore
    parent_id: str
    child_id: str
    client: httpx.AsyncClient
    deliveries: list[dict[str, Any]]
    delivered: asyncio.Event
    flags: list[bool]
    answer_started: asyncio.Event
    answer_deliveries: list[dict[str, Any]]

    async def offer(self, event: dict[str, Any], source: str) -> None:
        session_stream.publish(self.child_id, event)
        await child_questions.register_child_question(
            self.child_id, event, source, self.store, None
        )

    async def answer(self, **overrides: Any) -> dict[str, Any]:
        """Send a parent tool call through its real runner dispatch adapter."""
        from omnigent.runner.tool_dispatch import _execute_session_query_tool

        arguments = {
            **{
                key: self.deliveries[-1][key]
                for key in ("conversation_id", "elicitation_id", "generation")
            },
            "action": "answer",
            "content": {"Color?": "Blue"},
            **overrides,
        }
        output = await _execute_session_query_tool(
            "sys_session_answer_question",
            json.dumps(arguments),
            conversation_id=self.parent_id,
            server_client=self.client,
        )
        return json.loads(output)


@asynccontextmanager
async def question_family(
    db_uri: str,
    source: str,
    *,
    child_app: FastAPI | None = None,
    delivery_gate: asyncio.Event | None = None,
    answer_statuses: list[int] | None = None,
    answer_gate: asyncio.Event | None = None,
    answer_ack_gate: asyncio.Event | None = None,
    parent_answerable_questions: bool = True,
    bound_agent_id: str | None = None,
    delivery_cancelled: asyncio.Event | None = None,
    delivery_cancel_gate: asyncio.Event | None = None,
    answer_errors: list[BaseException] | None = None,
    runner_router: RunnerRouter | None = None,
    mcp_registry: McpRegistry | None = None,
) -> AsyncIterator[QuestionFamily]:
    """Supply caller-selected harnesses, real routes and a recording runner peer."""
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = bound_agent_id or uuid.uuid4().hex
    parent = store.create_conversation(
        agent_id=agent_id,
        harness_override=None if bound_agent_id else "claude-sdk",
        runner_id=uuid.uuid4().hex,
    )
    child = store.create_conversation(
        kind="sub_agent",
        title="worker:question",
        parent_conversation_id=parent.id,
        agent_id=agent_id,
        harness_override=None if bound_agent_id else source,
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=error.http_status,
            content={"error": {**error.fields, "code": error.code, "message": error.message}},
            headers={"Retry-After": "2"}
            if error.code == ErrorCode.PARENT_ANSWER_IN_FLIGHT
            else None,
        )

    app.state.runner_tunnel_tokens = None
    app.state.mcp_registry = mcp_registry
    router = APIRouter(prefix="/v1")
    agents = SqlAlchemyAgentStore(db_uri)
    register_hooks_routes(router, conversation_store=store, agent_store=agents)
    register_elicitations_routes(
        router, conversation_store=store, agent_store=agents, runner_router=runner_router
    )
    app.include_router(router)
    deliveries: list[dict[str, Any]] = []
    delivered = asyncio.Event()
    answer_started = asyncio.Event()
    answer_deliveries: list[dict[str, Any]] = []
    flags = [True]
    saved = (
        _globals._runner_client,
        _globals._conversation_store,
        feature_flags._serving_feature_flags,
        get_server_runner_router(),
    )
    saved_observations = child_questions._question_observations
    child_questions.start_child_question_registrations()
    owned_observer = child_questions.child_question_observer()
    previous_observer = pending_elicitations.set_elicitation_observer(owned_observer)
    child_client = (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=child_app), base_url="http://example.com"
        )
        if child_app
        else None
    )

    async def runner_peer(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload.get("type") == "child_question":
            deliveries.append(payload)
            delivered.set()
            if delivery_gate is not None:
                try:
                    await delivery_gate.wait()
                except asyncio.CancelledError:
                    if delivery_cancelled is not None:
                        delivery_cancelled.set()
                    if delivery_cancel_gate is not None:
                        await delivery_cancel_gate.wait()
                    raise
            return httpx.Response(
                200,
                json={
                    "child_question": payload["generation"],
                    **(
                        {"parent_answerable_questions": True}
                        if parent_answerable_questions
                        else {}
                    ),
                },
            )
        answer_deliveries.append(payload)
        answer_started.set()
        if answer_gate is not None:
            await answer_gate.wait()
        if answer_errors:
            raise answer_errors.pop(0)
        status = answer_statuses.pop(0) if answer_statuses else 200
        if status != 200:
            return httpx.Response(status)
        if child_client is not None:
            response = await child_client.post(
                request.url.path, json={"type": "approval", **payload["data"]}
            )
            if answer_ack_gate is not None and len(answer_deliveries) == 1:
                await answer_ack_gate.wait()
            return response
        return httpx.Response(204)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner_peer), base_url="http://example.com"
    ) as runner:
        _globals._runner_client = runner
        _globals._conversation_store = store
        set_server_runner_router(None)
        feature_flags.serve_feature_flags(
            lambda: feature_flags.FeatureFlags(
                enabled_features=frozenset({feature_flags.Feature.CHILD_QUESTIONS_TO_PARENT})
                if flags[0]
                else frozenset()
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://example.com",
            headers={"X-Omnigent-Orchestration-Source": parent.id},
        ) as client:
            try:
                yield QuestionFamily(
                    store,
                    parent.id,
                    child.id,
                    client,
                    deliveries,
                    delivered,
                    flags,
                    answer_started,
                    answer_deliveries,
                )
            finally:
                prior_router = saved[3]
                (
                    _globals._runner_client,
                    _globals._conversation_store,
                    feature_flags._serving_feature_flags,
                ) = saved[:3]
                set_server_runner_router(prior_router)
                child_questions._handoffs.clear()
                active_observer = pending_elicitations.set_elicitation_observer(None)
                pending_elicitations.reset_for_tests()
                pending_elicitations.set_elicitation_observer(
                    previous_observer if active_observer is owned_observer else active_observer
                )
                child_questions._question_observations = saved_observations
                reset_for_tests()
                if child_client:
                    await child_client.aclose()
