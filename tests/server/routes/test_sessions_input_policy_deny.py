"""Route regression tests for INPUT policy DENY persistence."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import ANY, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.policies.types import PolicyAction, PolicyResult
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.spec import AgentSpec
from omnigent.spec.types import GuardrailsSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.scheduled_runs import recorded_outcome, recording_run_outcomes
from tests.server.integration.test_scheduled_tasks_routes import _message

_CACHE_PATCH = "omnigent.server.routes.sessions.get_agent_cache"
_ENGINE_PATCH = "omnigent.server.routes.sessions.build_policy_engine"
_STREAM_PATCH = "omnigent.server.routes.sessions.session_stream"


@pytest.fixture
def route_client(db_uri: str) -> Iterator[tuple[TestClient, str]]:
    """Build a sessions route client with one agent-bound session."""
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    agent_store.create(
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        name="test-agent",
        bundle_location="087b7cb7ac30abf4debfaa578d052ec6/bundle",
    )
    conv = conversation_store.create_conversation(
        title="policy session",
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
    )

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
        ),
        prefix="/v1",
    )

    with TestClient(app) as client:
        yield client, conv.id


@pytest.mark.parametrize("evaluation_error", [False, True], ids=["deny", "evaluation-error"])
def test_input_policy_deny_persists_item_readable_from_items_api(
    route_client: tuple[TestClient, str],
    evaluation_error: bool,
) -> None:
    """Synchronous INPUT DENY both streams and persists the deny sentinel."""
    client, session_id = route_client
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        guardrails=GuardrailsSpec(policies=[]),
    )
    private_message = "private-policy-store-connection-details"
    reason = (
        "Denied by policy (policy evaluation error: RuntimeError)."
        if evaluation_error
        else "Request contains BLOCK_THIS_TOKEN"
    )
    deny_result = PolicyResult(
        action=PolicyAction.DENY,
        reason=reason,
    )

    async def _eval(_ctx: Any, **_kwargs: object) -> PolicyResult:
        if evaluation_error:
            raise RuntimeError(private_message)
        return deny_result

    with (
        patch(_CACHE_PATCH) as mock_cache,
        patch(_ENGINE_PATCH) as mock_build,
        patch(_STREAM_PATCH) as mock_stream,
    ):
        mock_cache.return_value.load.return_value.spec = spec
        mock_engine = mock_build.return_value
        mock_engine.evaluate = _eval
        mock_engine.apply_label_writes = lambda x: None

        resp = client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Trigger BLOCK_THIS_TOKEN please.",
                        }
                    ],
                },
            },
        )

    assert resp.status_code == 202
    assert resp.json() == {
        "queued": False,
        "denied": True,
        "reason": reason,
    }
    mock_stream.publish.assert_any_call(
        session_id,
        {
            "type": "response.output_text.delta",
            "delta": f"[Denied by policy: {reason}]",
            "message_id": ANY,
            "index": 0,
        },
    )

    items_resp = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
    assert items_resp.status_code == 200
    items = items_resp.json()["data"]
    assert [item["type"] for item in items] == ["message"]
    persisted = items[0]
    assert persisted["role"] == "assistant"
    assert persisted["model"] == "test-agent"
    assert persisted["content"] == [
        {
            "type": "output_text",
            "text": f"[Denied by policy: {reason}]",
        }
    ]
    assert private_message not in resp.text
    assert private_message not in items_resp.text
    assert private_message not in str(mock_stream.publish.call_args_list)


@pytest.mark.parametrize(
    ("agent_started", "outcome"), [(False, "policy_denied"), (True, "idle_unconfirmed")]
)
def test_only_a_denied_run_prompt_records_the_run_as_denied(
    route_client: tuple[TestClient, str], db_uri: str, agent_started: bool, outcome: str
) -> None:
    """A message denied after the run's agent started is a follow-up, not the run's prompt."""
    client, session_id = route_client
    conversations, runs = SqlAlchemyConversationStore(db_uri), SqlAlchemyScheduledTaskStore(db_uri)
    task_id, run_id = uuid4().hex, uuid4().hex
    runs.create(task_id, "nightly", "p", "FREQ=HOURLY", None, uuid4().hex, "UTC")
    runs.create_run(run_id, task_id, "running", 42, conversation_id=session_id)
    conversations.set_labels(session_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_id})
    if agent_started:
        conversations.append(session_id, [_message("assistant", "resp_1", "working")])

    async def deny(_ctx: Any, **_kwargs: object) -> PolicyResult:
        return PolicyResult(action=PolicyAction.DENY, reason="blocked by policy")

    with (
        recording_run_outcomes(conversations, runs),
        patch(_CACHE_PATCH) as mock_cache,
        patch(_ENGINE_PATCH) as mock_build,
    ):
        mock_cache.return_value.load.return_value.spec = AgentSpec(
            spec_version=1, name="test-agent", guardrails=GuardrailsSpec(policies=[])
        )
        mock_build.return_value.evaluate = deny
        content = [{"type": "input_text", "text": "summarize"}]
        response = client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": {"role": "user", "content": content}},
        )
    assert response.json()["denied"] is True
    run = runs.get_run(run_id)
    assert run is not None and (run.status, run.error_code) == ("succeeded", None)
    assert recorded_outcome(runs, run_id) == (outcome, "turn_ended")
