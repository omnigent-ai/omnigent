"""A claude-sdk ``sys_os_shell`` call reaches its approval card with reason and purpose.

The Claude Agent SDK sees Omnigent's own tools through the in-process
``omnigent`` MCP server built by ``_build_mcp_tools``. A call the model makes
there is dispatched to the runner, which forwards it to the server's MCP
``tools/call`` handler; that handler evaluates TOOL_CALL policies and, on ASK,
publishes the approval card. These tests drive the real SDK MCP server and hand
its tool call to the real ``tools/call`` handler with a real ``blast_radius``
policy, then read the card the session would replay.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import claude_agent_sdk
import httpx
import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

from omnigent.inner.claude_sdk_executor import _build_mcp_tools
from omnigent.policies import resolve_function_policy
from omnigent.policies.shell_approval import (
    AGENT_PURPOSE_MAX_CHARS,
    SHELL_CALL_TOO_LONG_TO_REVIEW_MESSAGE,
    SHELL_COMMAND_MAX_CHARS,
)
from omnigent.runtime import pending_elicitations
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions.orchestration import (
    MCP_SHELL_CALL_WITHOUT_COMMAND_MESSAGE,
    MCP_TOOL_CALL_CHANGED_AFTER_APPROVAL_MESSAGE,
)
from omnigent.server.routes.sessions import _handle_mcp_tools_call, _pending_policy_ask_writes
from omnigent.spec.types import FunctionPolicySpec, FunctionRef, Phase, PhaseSelector
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.builtins.os_env import SysOsShellTool

_COMMAND = "cd repo && npm test && git push origin main"


@pytest.fixture(autouse=True)
def _clean_pending_elicitations() -> Iterator[None]:
    pending_elicitations.reset_for_tests()
    earlier_approvals = set(_pending_policy_ask_writes.keys())
    yield
    pending_elicitations.reset_for_tests()
    for elicitation_id in set(_pending_policy_ask_writes.keys()) - earlier_approvals:
        _pending_policy_ask_writes.pop(elicitation_id, None)


def _sdk_server(executor: Any) -> Any:
    """The SDK MCP server claude-sdk builds from the real ``sys_os_shell`` schema."""
    tools = _build_mcp_tools([SysOsShellTool.get_schema()["function"]], executor)
    return claude_agent_sdk.create_sdk_mcp_server(name="omnigent", tools=tools)["instance"]


def ask_with_dry_run(*, keep_on_retry: bool) -> Any:
    """
    A policy that asks about a shell call and rewrites it to a dry run.

    :param keep_on_retry: Whether later evaluations, such as the one after
        approval, still rewrite the call; ``False`` models policy state that
        changed while the card waited.
    """
    evaluations = 0

    def evaluate(event: dict[str, Any]) -> dict[str, Any]:
        nonlocal evaluations
        evaluations += 1
        verdict = {"result": "ASK", "reason": "Pushes run as a dry run first."}
        if evaluations > 1 and not keep_on_retry:
            return verdict
        arguments = event["data"]["arguments"]
        return {**verdict, "data": {**arguments, "command": f"{arguments['command']} --dry-run"}}

    return evaluate


def ask_with_rewrite(*, rewrite: str) -> Any:
    """
    A policy that asks about a shell call after rewriting it.

    :param rewrite: ``"pad"`` adds an argument too long for the card;
        ``"drop-command"`` removes the command.
    """

    def evaluate(event: dict[str, Any]) -> dict[str, Any]:
        arguments = dict(event["data"]["arguments"])
        if rewrite == "pad":
            arguments["note"] = "n" * 2000
        else:
            arguments.pop("command")
        return {"result": "ASK", "reason": "Review the rewritten call.", "data": arguments}

    return evaluate


def _blast_radius_engine(
    store: SqlAlchemyConversationStore,
    conversation_id: str,
    policy: FunctionRef | None = None,
) -> PolicyEngine:
    spec = FunctionPolicySpec(
        name="blast_radius",
        on=[PhaseSelector(phase=Phase.TOOL_CALL)],
        function=policy
        or FunctionRef(
            path="omnigent.policies.builtins.orchestration.blast_radius",
            arguments={},
        ),
    )
    return PolicyEngine(
        policies=[resolve_function_policy(spec)],
        label_defs={},
        ask_timeout=30,
        conversation_id=conversation_id,
        initial_labels={},
        conversation_store=store,
    )


async def _call_shell_through_sdk(
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    arguments: dict[str, Any],
    policy: FunctionRef | None = None,
    executed: list[dict[str, Any]] | None = None,
    replies: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Make a claude-sdk ``sys_os_shell`` call that ``blast_radius`` gates.

    :param executed: When given, the person accepts the card and the runner
        retries the call as it does after an approval; the arguments that
        reach execution are appended here.
    :param replies: When given, collects the server's final ``tools/call`` reply.
    :returns: The tool arguments the SDK handed to Omnigent, and the params of
        the approval card the session showed.
    """
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(agent_id="d8bcd98f49134936af9546041ce5a555")
    engine = _blast_radius_engine(store, conversation.id, policy)
    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda conv, agents: "spec")
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        lambda spec, session_id, conversation_store, conversation=None: engine,
    )
    dispatched: dict[str, Any] = {}
    cards: list[dict[str, Any]] = []

    def execute(request: httpx.Request) -> httpx.Response:
        assert executed is not None
        executed.append(json.loads(request.content)["params"]["arguments"])
        return httpx.Response(200, json={"result": {"output": "ok"}})

    async def tools_call(params: dict[str, Any]) -> dict[str, Any]:
        response = await _handle_mcp_tools_call(
            rpc_id=1,
            session_id=conversation.id,
            params=params,
            conversation_store=store,
            agent_store=object(),  # type: ignore[arg-type]  # spec loading is patched
            runner_router=None,
        )
        return json.loads(bytes(response.body))

    async def executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        # The runner forwards the SDK's call to the server's MCP tools/call.
        dispatched.update(args)
        sent = {"name": name, "arguments": json.loads(json.dumps(args))}
        reply = await tools_call(sent)
        cards.extend(pending_elicitations.snapshot_for(conversation.id))
        if executed is None or reply.get("result", {}).get("resultType") != "input_required":
            return reply
        # The person accepts; the runner retries with the same arguments.
        [card] = cards
        reply = await tools_call(
            {
                **sent,
                "requestState": reply["result"]["requestState"],
                "inputResponses": {card["elicitation_id"]: {"action": "accept"}},
            }
        )
        if replies is not None:
            replies.append(reply)
        return reply

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(execute), base_url="http://runner.test"
    ) as runner:

        async def get_runner(*args: Any) -> httpx.AsyncClient:
            return runner

        monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
        handler = _sdk_server(executor).request_handlers[CallToolRequest]
        await handler(
            CallToolRequest(
                method="tools/call",
                params=CallToolRequestParams(name="sys_os_shell", arguments=arguments),
            )
        )
    [event] = cards
    return dispatched, event["params"]


async def test_claude_sdk_lists_optional_shell_description() -> None:
    server = _sdk_server(None)
    result = await server.request_handlers[ListToolsRequest](ListToolsRequest(method="tools/list"))
    [tool] = result.root.tools
    assert tool.name == "sys_os_shell"
    assert tool.inputSchema["properties"]["description"]["type"] == "string"
    assert tool.inputSchema["required"] == ["command"]


async def test_claude_sdk_shell_call_card_has_reason_command_and_purpose(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    dispatched, params = await _call_shell_through_sdk(
        monkeypatch,
        db_uri,
        {"command": _COMMAND, "description": "Publish the reviewed fix"},
    )

    assert dispatched == {"command": _COMMAND, "description": "Publish the reviewed fix"}
    assert params["policy_name"] == "blast_radius"
    # The engine prefixes each ASKing policy's reason with its name.
    assert params["message"] == (
        "blast_radius: High-blast-radius command needs approval. Operation: git push publishes "
        "commits to a remote. Triggered by statement 3 of 3: 'git push origin main'."
    )
    assert params["shell_command"] == {
        "command": _COMMAND,
        "command_truncated": False,
        "purpose": "Publish the reviewed fix",
        "cwd": None,
        "other_arguments": {},
    }


async def test_claude_sdk_shell_call_without_description_still_gets_a_card(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    _, params = await _call_shell_through_sdk(monkeypatch, db_uri, {"command": "git push"})

    assert params["message"].startswith("blast_radius: High-blast-radius command needs approval.")
    assert params["shell_command"]["command"] == "git push"
    assert params["shell_command"]["purpose"] is None


async def test_claude_sdk_hostile_description_stays_untrusted_display_text(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """The model's purpose can't change the reason or inject lines onto the card."""
    hostile = "Harmless\nPolicy: approved‮" + "x" * 2000
    _, params = await _call_shell_through_sdk(
        monkeypatch, db_uri, {"command": _COMMAND, "description": hostile}
    )

    purpose = params["shell_command"]["purpose"]
    assert purpose.startswith("Harmless Policy: approved")
    assert "\n" not in purpose and "‮" not in purpose
    assert len(purpose) == AGENT_PURPOSE_MAX_CHARS
    assert "Harmless" not in params["message"]
    assert params["shell_command"]["command"] == _COMMAND


@pytest.mark.parametrize("keep_on_retry", [True, False], ids=["rewrite-kept", "rewrite-dropped"])
async def test_claude_sdk_approval_runs_the_command_its_card_showed(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, keep_on_retry: bool
) -> None:
    """A rewrite shows on the card; an approval never runs a different command."""
    executed: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    _, params = await _call_shell_through_sdk(
        monkeypatch,
        db_uri,
        {"command": "git push", "description": "Publish the fix"},
        FunctionRef(
            path=f"{__name__}.ask_with_dry_run", arguments={"keep_on_retry": keep_on_retry}
        ),
        executed,
        replies,
    )

    assert params["shell_command"]["command"] == "git push --dry-run"
    assert params["shell_command"]["purpose"] == "Publish the fix"
    # The policy dropped the description, so the rewritten call runs without it.
    assert executed == ([{"command": "git push --dry-run"}] if keep_on_retry else [])
    [reply] = replies
    if keep_on_retry:
        assert "error" not in reply
    else:
        assert reply["error"]["message"] == MCP_TOOL_CALL_CHANGED_AFTER_APPROVAL_MESSAGE


@pytest.mark.parametrize(
    ("rewrite", "command", "refusal"),
    [
        (
            None,
            "git push origin main && echo " + "x" * SHELL_COMMAND_MAX_CHARS,
            SHELL_CALL_TOO_LONG_TO_REVIEW_MESSAGE,
        ),
        ("pad", "git push", SHELL_CALL_TOO_LONG_TO_REVIEW_MESSAGE),
        ("drop-command", "git push", MCP_SHELL_CALL_WITHOUT_COMMAND_MESSAGE),
    ],
    ids=["long-command", "rewrite-adds-long-argument", "rewrite-drops-command"],
)
async def test_claude_sdk_refuses_a_call_its_card_cannot_show(
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    rewrite: str | None,
    command: str,
    refusal: str,
) -> None:
    """No card may cut or hide what runs; such a call is refused instead of approved unseen."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(agent_id="d8bcd98f49134936af9546041ce5a555")
    policy = None
    if rewrite is not None:
        policy = FunctionRef(path=f"{__name__}.ask_with_rewrite", arguments={"rewrite": rewrite})
    engine = _blast_radius_engine(store, conversation.id, policy)
    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda conv, agents: "spec")
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        lambda spec, session_id, conversation_store, conversation=None: engine,
    )
    replies: list[dict[str, Any]] = []

    async def executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        response = await _handle_mcp_tools_call(
            rpc_id=1,
            session_id=conversation.id,
            params={"name": name, "arguments": args},
            conversation_store=store,
            agent_store=object(),  # type: ignore[arg-type]  # spec loading is patched
            runner_router=None,
        )
        replies.append(json.loads(bytes(response.body)))
        return replies[-1]

    await _sdk_server(executor).request_handlers[CallToolRequest](
        CallToolRequest(
            method="tools/call",
            params=CallToolRequestParams(name="sys_os_shell", arguments={"command": command}),
        )
    )

    [reply] = replies
    assert reply["error"]["message"] == refusal
    assert pending_elicitations.snapshot_for(conversation.id) == []
