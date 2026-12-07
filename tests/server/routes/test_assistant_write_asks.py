"""Otto's write tools ask first, and the approval card carries the exact call.

These drive the MCP ``tools/call`` route for a session that the write policy asks about. The
policy is stubbed to return the ASK the bundle's ``ask_first_writes`` policy returns, so these
tests cover the server path: the card on the elicitation, the approve that runs the exact
arguments, and the decline that writes nothing.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runner.mcp_execution_registry import MCP_DECLINE_IS_ANSWER_PARAM
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import (
    _handle_mcp_tools_call,
    _pending_policy_ask_writes,
)
from omnigent.spec.types import Phase, PolicyAction
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_SESSION_ID = "c1d2e3f4a5b64c7d8e9f0a1b2c3d4e5f"
_PROJECT_ID = "0123456789abcdef0123456789abcdef"
_ELICITATION_ID = "elicit_card_under_test"
_POLICY_NAME = "ask_first_writes"

WRITE_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("assistant_project_create", {"name": "Docs refresh"}),
    (
        "assistant_ticket_create",
        {
            "project": _PROJECT_ID,
            "title": "Rows drop on page two",
            "description": "Reproduced on the export page.",
            "labels": [{"key": "kind", "value": "bug"}],
        },
    ),
    (
        "assistant_ticket_update",
        {
            "project": _PROJECT_ID,
            "ticket_id": "ticket_one",
            "title": "Rows drop on page two (fixed)",
            "add_labels": [{"key": "area", "value": "export"}],
            "remove_labels": ["triage"],
        },
    ),
    (
        "assistant_role_session_open",
        {"project": _PROJECT_ID, "identity_id": "product_designer"},
    ),
    ("assistant_sessions_archive", {"session_ids": ["session_one", "session_two"]}),
]


class _Engine:
    """Only the label and state writes an approved ASK applies; none here."""

    def apply_label_writes(self, set_labels: dict[str, str]) -> None:
        raise AssertionError("no label writes are expected")

    def apply_state_updates(self, updates: list[Any], *, approved: bool = False) -> None:
        raise AssertionError("no state writes are expected")


class _Recorder:
    """Collects the elicitation events the session stream publishes."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, session_id: str, event: dict[str, Any]) -> None:
        self.events.append(event)


@pytest.fixture()
def session_store(db_uri: str) -> SqlAlchemyConversationStore:
    store = SqlAlchemyConversationStore(db_uri)
    store.create_conversation(
        conversation_id=_SESSION_ID, agent_id="d8bcd98f49134936af9546041ce5a555"
    )
    return store


@pytest.fixture()
def dispatched(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Runner executions, recorded. The fake runner answers every call with ``ok``."""
    calls: list[dict[str, Any]] = []

    def execute(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": "ok"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(execute), base_url="http://runner")

    async def runner_client(*args: Any) -> httpx.AsyncClient:
        return client

    monkeypatch.setattr(sessions_mod, "_get_runner_client", runner_client)
    return calls


@pytest.fixture()
def events(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(orchestration.session_stream, "publish", recorder.publish)
    monkeypatch.setattr(
        orchestration, "_publish_elicitation_request_to_ancestors", lambda *args: None
    )
    return recorder


def _policy_says(monkeypatch: pytest.MonkeyPatch, *verdicts: PolicyResult) -> None:
    """Answer each TOOL_CALL evaluation with the next verdict, in order."""
    remaining = list(verdicts)

    async def evaluate(
        session_id: str, spec: Any, store: Any, conv: Any, ctx: EvaluationContext
    ) -> tuple[_Engine, PolicyResult]:
        if ctx.phase != Phase.TOOL_CALL:
            return _Engine(), PolicyResult(action=PolicyAction.ALLOW)
        return _Engine(), remaining.pop(0)

    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda *args: "spec")
    monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)


def _ask() -> PolicyResult:
    return PolicyResult(
        action=PolicyAction.ASK,
        reason="Otto needs your approval before it makes this change.",
        deciding_policies=[_POLICY_NAME],
    )


async def _call(store: SqlAlchemyConversationStore, params: dict[str, Any]) -> dict[str, Any]:
    response = await _handle_mcp_tools_call(
        rpc_id=1,
        session_id=_SESSION_ID,
        params=params,
        conversation_store=store,
        agent_store=None,  # type: ignore[arg-type]
        runner_router=None,
    )
    return json.loads(bytes(response.body))


def _elicitations(recorder: _Recorder) -> list[dict[str, Any]]:
    return [
        event for event in recorder.events if event.get("type") == "response.elicitation_request"
    ]


@pytest.mark.parametrize(("tool", "arguments"), WRITE_CALLS)
@pytest.mark.asyncio
async def test_each_write_tool_asks_with_a_card_of_its_exact_arguments(
    monkeypatch: pytest.MonkeyPatch,
    session_store: SqlAlchemyConversationStore,
    dispatched: list[dict[str, Any]],
    events: _Recorder,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    _policy_says(monkeypatch, _ask())

    try:
        response = await _call(session_store, {"name": tool, "arguments": arguments})
        [request] = _elicitations(events)
        params = request["params"]
        card = params["assistant_card"]

        assert "requestState" in response["result"], response
        # A cancel is the card's answer for Otto, not a stop for its turn.
        mrtr_params = response["result"]["inputRequests"][request["elicitation_id"]]["params"]
        assert mrtr_params[MCP_DECLINE_IS_ANSWER_PARAM] is True
        assert dispatched == []
        assert card["tool"] == tool
        assert card["arguments"] == arguments
        assert [field["key"] for field in card["fields"]] == list(arguments)
        assert params["content_preview"] == json.dumps(arguments)[:1024]
    finally:
        _pending_policy_ask_writes.clear()


@pytest.mark.parametrize(("tool", "arguments"), WRITE_CALLS)
@pytest.mark.asyncio
async def test_approving_runs_the_tool_with_exactly_the_card_arguments(
    monkeypatch: pytest.MonkeyPatch,
    session_store: SqlAlchemyConversationStore,
    dispatched: list[dict[str, Any]],
    events: _Recorder,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    _policy_says(monkeypatch, _ask(), PolicyResult(action=PolicyAction.ALLOW))

    try:
        initial = await _call(session_store, {"name": tool, "arguments": arguments})
        retry = await _call(
            session_store,
            {
                "name": tool,
                "arguments": arguments,
                "requestState": initial["result"]["requestState"],
                "inputResponses": {_elicited_id(events): {"action": "accept"}},
            },
        )

        assert "error" not in retry, retry
        assert [call["params"]["name"] for call in dispatched] == [tool]
        assert dispatched[0]["params"]["arguments"] == arguments
    finally:
        _pending_policy_ask_writes.clear()


@pytest.mark.parametrize("resolve_route_first", [False, True])
@pytest.mark.parametrize("verdict", ["decline", "cancel"])
@pytest.mark.asyncio
async def test_declining_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
    session_store: SqlAlchemyConversationStore,
    dispatched: list[dict[str, Any]],
    events: _Recorder,
    verdict: str,
    resolve_route_first: bool,
) -> None:
    tool, arguments = WRITE_CALLS[2]
    _policy_says(monkeypatch, _ask(), PolicyResult(action=PolicyAction.ALLOW))

    try:
        initial = await _call(session_store, {"name": tool, "arguments": arguments})
        if resolve_route_first:
            # The resolve route drops a declined entry; the retry may arrive after it.
            _pending_policy_ask_writes.pop(_elicited_id(events))
        retry = await _call(
            session_store,
            {
                "name": tool,
                "arguments": arguments,
                "requestState": initial["result"]["requestState"],
                "inputResponses": {_elicited_id(events): {"action": verdict}},
            },
        )

        assert retry["error"]["message"] == "Tool call denied by user"
        assert dispatched == []
    finally:
        _pending_policy_ask_writes.clear()


@pytest.mark.asyncio
async def test_a_changed_call_after_approval_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
    session_store: SqlAlchemyConversationStore,
    dispatched: list[dict[str, Any]],
    events: _Recorder,
) -> None:
    tool, arguments = WRITE_CALLS[1]
    _policy_says(monkeypatch, _ask(), PolicyResult(action=PolicyAction.ALLOW))

    try:
        initial = await _call(session_store, {"name": tool, "arguments": arguments})
        retry = await _call(
            session_store,
            {
                "name": tool,
                "arguments": {**arguments, "title": "Something else"},
                "requestState": initial["result"]["requestState"],
                "inputResponses": {_elicited_id(events): {"action": "accept"}},
            },
        )

        assert "do not match" in retry["error"]["message"]
        assert dispatched == []
    finally:
        _pending_policy_ask_writes.clear()


@pytest.mark.asyncio
async def test_a_tool_the_policy_does_not_name_gets_no_card(
    monkeypatch: pytest.MonkeyPatch,
    session_store: SqlAlchemyConversationStore,
    dispatched: list[dict[str, Any]],
    events: _Recorder,
) -> None:
    _policy_says(monkeypatch, _ask())

    try:
        response = await _call(
            session_store, {"name": "assistant_flag", "arguments": {"reason": "Look"}}
        )

        [request] = _elicitations(events)
        assert "assistant_card" not in request["params"]
        mrtr_params = response["result"]["inputRequests"][request["elicitation_id"]]["params"]
        assert MCP_DECLINE_IS_ANSWER_PARAM not in mrtr_params
    finally:
        _pending_policy_ask_writes.clear()


def _elicited_id(events: _Recorder) -> str:
    [request] = _elicitations(events)
    return request["elicitation_id"]
