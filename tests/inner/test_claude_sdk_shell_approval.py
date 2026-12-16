"""A claude-sdk shell call reaches its approval card with reason, purpose and cwd.

The Claude Agent SDK sees Omnigent's own tools through the in-process
``omnigent`` MCP server built by ``_build_mcp_tools``. A call the model makes
there is dispatched to the runner, which forwards it to the server's MCP
``tools/call`` handler; that handler evaluates TOOL_CALL policies and, on ASK,
publishes the approval card. These tests drive the real SDK MCP server and hand
its tool call to the real ``tools/call`` handler with a real ``blast_radius``
policy, then read the card the session would replay. Claude's built-in Bash
reaches policy through its PreToolUse hook instead, covered at the end.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import claude_agent_sdk
import httpx
import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor, _build_mcp_tools
from omnigent.policies import resolve_function_policy
from omnigent.policies.shell_approval import AGENT_PURPOSE_MAX_CHARS
from omnigent.runner import pending_approvals
from omnigent.runner.policy_proxy import _evaluate_policy_via_omnigent
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload, TurnContext
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.orchestration import (
    MCP_SHELL_CALL_WITHOUT_COMMAND_MESSAGE,
    MCP_TOOL_CALL_CHANGED_AFTER_APPROVAL_MESSAGE,
)
from omnigent.server.routes.sessions import _handle_mcp_tools_call, _pending_policy_ask_writes
from omnigent.server.schemas import PolicyEvaluationRequestEvent
from omnigent.spec.types import AgentSpec, FunctionPolicySpec, FunctionRef, Phase, PhaseSelector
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

    :param rewrite: ``"pad"`` adds a long argument; ``"drop-command"``
        removes the command.
    """

    def evaluate(event: dict[str, Any]) -> dict[str, Any]:
        arguments = dict(event["data"]["arguments"])
        if rewrite == "pad":
            arguments["note"] = "n" * 2000
        else:
            arguments.pop("command")
        return {"result": "ASK", "reason": "Review the rewritten call.", "data": arguments}

    return evaluate


def ask_with_changing_rewrite(*, first: dict[str, Any], later: dict[str, Any]) -> Any:
    """
    A policy that asks about a call and replaces its arguments.

    :param first: The arguments the approval card shows.
    :param later: The arguments every later evaluation returns, such as the
        one after approval.
    """
    evaluations = 0

    def evaluate(event: dict[str, Any]) -> dict[str, Any]:
        nonlocal evaluations
        evaluations += 1
        data = first if evaluations == 1 else later
        return {"result": "ASK", "reason": "Review the rewritten call.", "data": data}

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
        "purpose": "Publish the reviewed fix",
        "cwd": None,
        "other_arguments": {},
        "targets": [],
        "targets_omitted": 0,
        # The statement the card highlights: "git push origin main".
        "trigger": {"start": 23, "end": 43},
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
    ("first", "later", "runs"),
    [
        # Mapping order is not part of the call.
        (
            {"command": "ls", "env": {"A": "1", "B": "2"}},
            {"env": {"B": "2", "A": "1"}, "command": "ls"},
            True,
        ),
        (
            {"command": "ls", "steps": [{"run": ["a", {"deep": None}]}]},
            {"command": "ls", "steps": [{"run": ["a", {"deep": None}]}]},
            True,
        ),
        # Values Python equates but the runner would receive differently.
        ({"command": "ls", "sandbox": True}, {"command": "ls", "sandbox": 1}, False),
        ({"command": "ls", "timeout": 1}, {"command": "ls", "timeout": 1.0}, False),
        (
            {"command": "ls", "steps": [{"run": ["a", {"deep": None}]}]},
            {"command": "ls", "steps": [{"run": ["a", {"deep": 0}]}]},
            False,
        ),
        (
            {"command": "ls", "env": {"A": "1"}},
            {"command": "ls", "env": {"A": "1", "B": "2"}},
            False,
        ),
    ],
    ids=["reordered", "nested-same", "bool-vs-int", "int-vs-float", "nested-differs", "key-added"],
)
async def test_claude_sdk_approval_covers_exactly_the_rewrite_its_card_showed(
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    first: dict[str, Any],
    later: dict[str, Any],
    runs: bool,
) -> None:
    """After approval the policy's rewrite must still be the call the card showed."""
    executed: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    await _call_shell_through_sdk(
        monkeypatch,
        db_uri,
        {"command": "ls"},
        FunctionRef(
            path=f"{__name__}.ask_with_changing_rewrite",
            arguments={"first": first, "later": later},
        ),
        executed,
        replies,
    )

    [reply] = replies
    if runs:
        assert "error" not in reply
        assert executed == [later]
    else:
        assert reply["error"]["message"] == MCP_TOOL_CALL_CHANGED_AFTER_APPROVAL_MESSAGE
        assert executed == []


async def test_claude_sdk_large_call_is_approved_without_holding_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """
    A call with megabytes of text and many values is shown, bound and retried
    while the event loop keeps running: nothing encodes it for the preview or
    the binding, and the walks that read it run off the loop.
    """
    loop_thread = threading.get_ident()
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.001)
            ticks += 1

    walks: list[tuple[str, bool, int]] = []
    gave_up_on_the_loop: list[str] = []
    for name in ("_same_tool_arguments", "_snapshot_tool_arguments"):
        real_walk = getattr(orchestration, name)

        def walk(*values: Any, budget: int | None, _real: Any = real_walk, _name: str = name):
            ticks_before = ticks
            try:
                result = _real(*values, budget=budget)
            except orchestration._ApprovalWalkOverBudget:
                assert threading.get_ident() == loop_thread
                gave_up_on_the_loop.append(_name)
                raise
            walks.append((_name, threading.get_ident() == loop_thread, ticks - ticks_before))
            return result

        monkeypatch.setattr(orchestration, name, walk)

    encoded_lengths: list[int] = []

    class _MeasuredJson:
        """The ``json`` module, noting how much text each encode produced."""

        def __getattr__(self, attribute: str) -> Any:
            return getattr(json, attribute)

        @staticmethod
        def dumps(value: Any, **options: Any) -> str:
            text = json.dumps(value, **options)
            encoded_lengths.append(len(text))
            return text

    monkeypatch.setattr(orchestration, "json", _MeasuredJson())
    arguments = {
        "command": "git push origin main",
        "note": "n" * 6_000_000,
        "batch": [{"index": index, "name": f"item-{index}"} for index in range(150_000)],
    }
    executed: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    ticker = asyncio.create_task(tick())
    try:
        _, params = await _call_shell_through_sdk(
            monkeypatch,
            db_uri,
            arguments,
            # Returns the call as its rewrite, so the binding copies it too.
            FunctionRef(path=f"{__name__}.ask_with_rewrite", arguments={"rewrite": "pad"}),
            executed,
            replies,
        )
    finally:
        ticker.cancel()

    reviewed = {**arguments, "note": "n" * 2000}
    assert params["shell_command"]["command"] == arguments["command"]
    assert params["content_preview"] == json.dumps(reviewed)[:1024]
    assert "error" not in replies[0]
    assert executed == [reviewed]
    # The rewrite is copied for the card and again on the retry; the agent's
    # arguments and the rewrite are each checked against what was approved.
    expected_walks = [
        "_same_tool_arguments",
        "_same_tool_arguments",
        "_snapshot_tool_arguments",
        "_snapshot_tool_arguments",
    ]
    # Each stopped at its budget on the loop, then ran to the end off it.
    assert sorted(gave_up_on_the_loop) == expected_walks
    assert sorted(name for name, _on_loop, _ticks in walks) == expected_walks
    for name, on_loop, ticks_during in walks:
        assert not on_loop, f"{name} read the whole call on the event loop"
        assert ticks_during >= 1, f"the event loop never ran during {name}"
    # The binding and the preview never encode the call; only small bodies are encoded here.
    assert max(encoded_lengths) < 4096


async def test_claude_sdk_long_call_reaches_its_card_whole(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """A long call, and a long argument a policy adds, reach the card uncut."""
    command = "git push origin main && echo " + "x" * 20_000
    _, params = await _call_shell_through_sdk(
        monkeypatch,
        db_uri,
        {"command": command},
        FunctionRef(path=f"{__name__}.ask_with_rewrite", arguments={"rewrite": "pad"}),
    )

    assert params["shell_command"]["command"] == command
    assert params["shell_command"]["other_arguments"] == {"note": "n" * 2000}


async def test_claude_sdk_refuses_a_call_with_no_command_to_show(
    monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    """A rewrite that drops the command is refused instead of approved unseen."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(agent_id="d8bcd98f49134936af9546041ce5a555")
    policy = FunctionRef(
        path=f"{__name__}.ask_with_rewrite", arguments={"rewrite": "drop-command"}
    )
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
            params=CallToolRequestParams(name="sys_os_shell", arguments={"command": "git push"}),
        )
    )

    [reply] = replies
    assert reply["error"]["message"] == MCP_SHELL_CALL_WITHOUT_COMMAND_MESSAGE
    assert pending_elicitations.snapshot_for(conversation.id) == []


async def _wait_for_card(conversation_id: str) -> dict[str, Any]:
    for _ in range(2000):
        cards = pending_elicitations.snapshot_for(conversation_id)
        if cards:
            return cards[0]
        await asyncio.sleep(0.005)
    raise AssertionError("no approval card was published")


@pytest.mark.parametrize(
    ("command", "targets", "reason_end"),
    [
        (
            "cd build && rm -rf out ../stale",
            [("build/out", True), ("build/../stale", False)],
            "Triggered by statement 2 of 2: 'rm -rf out ../stale', which deletes 'build/out', "
            "'build/../stale' (relative to where the command starts).",
        ),
        # ``eval`` can change the shell's directory unseen, so the card must
        # not present the starting directory's ``x`` as the path deleted.
        (
            "eval 'cd /work/elsewhere' && rm -rf x",
            [("x", False)],
            "Triggered by: 'rm -rf x'.",
        ),
        # ``{ cd a }`` here is three arguments to echo, not a directory change.
        (
            "echo { cd a } && rm -rf x",
            [("x", False)],
            "Triggered by statement 2 of 2: 'rm -rf x'.",
        ),
        (
            "cd a && 2>/dev/null eval cd b && rm -rf x",
            [("x", False)],
            "Triggered by statement 3 of 3: 'rm -rf x', after 'cd a'.",
        ),
    ],
    ids=["followed-cd", "eval-hides-cd", "braces-are-words", "redirected-eval"],
)
async def test_claude_sdk_runner_sends_the_shell_cwd_to_the_card(
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    tmp_path: Path,
    command: str,
    targets: list[tuple[str, bool]],
    reason_end: str,
) -> None:
    """
    The runner's real dispatch tells the server where ``sys_os_shell`` starts,
    so the card shows that cwd and the paths the command deletes, resolved
    only where nothing in the command could move them.
    """
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(agent_id="d8bcd98f49134936af9546041ce5a555")
    engine = _blast_radius_engine(store, conversation.id)
    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda conv, agents: "spec")
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        lambda spec, session_id, conversation_store, conversation=None: engine,
    )
    executed: list[dict[str, Any]] = []

    def runner_execute(request: httpx.Request) -> httpx.Response:
        executed.append(json.loads(request.content)["params"]["arguments"])
        return httpx.Response(200, json={"result": {"output": "ok"}})

    async def server_mcp(request: httpx.Request) -> httpx.Response:
        rpc = json.loads(request.content)
        response = await _handle_mcp_tools_call(
            rpc_id=rpc["id"],
            session_id=conversation.id,
            params=rpc["params"],
            conversation_store=store,
            agent_store=object(),  # type: ignore[arg-type]  # spec loading is patched
            runner_router=None,
        )
        return httpx.Response(200, content=bytes(response.body))

    spec = AgentSpec(spec_version=1, name="shell-agent")
    pending_approvals.reset_for_tests()
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(runner_execute), base_url="http://runner.test"
        ) as runner,
        httpx.AsyncClient(
            transport=httpx.MockTransport(server_mcp), base_url="http://server.test"
        ) as server,
    ):

        async def get_runner(*args: Any) -> httpx.AsyncClient:
            return runner

        monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
        proxy = ProxyMcpManager(conversation.id, server)

        async def dispatch(name: str, args: dict[str, Any]) -> str:
            # The runner's dispatch of the call claude-sdk handed it.
            return await execute_tool(
                tool_name=name,
                arguments=json.dumps(args),
                agent_spec=spec,
                conversation_id=conversation.id,
                runner_workspace=tmp_path,
                mcp_manager=proxy,  # type: ignore[arg-type]  # the session's real MCP route
            )

        handler = _sdk_server(dispatch).request_handlers[CallToolRequest]
        call = asyncio.create_task(
            handler(
                CallToolRequest(
                    method="tools/call",
                    params=CallToolRequestParams(
                        name="sys_os_shell",
                        arguments={"command": command, "description": "Clear stale output"},
                    ),
                )
            )
        )
        try:
            card = await _wait_for_card(conversation.id)
            # The runner parks on the approval once the server's reply reaches it.
            for _ in range(2000):
                if pending_approvals.resolve(card["elicitation_id"], approved=True):
                    break
                await asyncio.sleep(0.005)
            else:
                raise AssertionError("the runner never parked on the approval")
            await asyncio.wait_for(call, timeout=10)
        finally:
            call.cancel()
            pending_approvals.reset_for_tests()

    shell_command = card["params"]["shell_command"]
    assert shell_command["cwd"] == str(tmp_path)
    assert shell_command["targets"] == [
        {"path": f"{tmp_path}/{path}" if resolved or "/" in path else path, "resolved": resolved}
        for path, resolved in targets
    ]
    assert card["params"]["message"].endswith(reason_end)
    # The cwd is display context only; the approved call runs as the agent sent it.
    assert executed == [{"command": command, "description": "Clear stale output"}]


async def test_claude_sdk_builtin_bash_sends_its_cwd_to_the_policy_server() -> None:
    """
    Claude's built-in Bash hook passes the cwd Claude reports through the real
    executor adapter, harness event and runner proxy to the server's evaluate
    request, whose ``context.cwd`` the approval card shows.
    """
    import claude_agent_sdk as sdk

    executor = ClaudeSDKExecutor(permission_mode="bypassPermissions")
    adapter = ExecutorAdapter(executor_factory=lambda: executor)  # type: ignore[arg-type,return-value]
    queue: asyncio.Queue[Any] = asyncio.Queue()
    turn = TurnContext(response_id="resp_1", event_queue=queue, cancelled=asyncio.Event())
    adapter._current_ctx = turn
    executor._policy_evaluator = adapter._stable_policy_evaluator  # type: ignore[attr-defined]
    options = sdk.ClaudeAgentOptions()
    executor._install_bash_policy_hook(sdk, options)
    bash_hook = options.hooks["PreToolUse"][-1].hooks[0]
    tool_input = {"command": "rm -rf build", "description": "Clean"}

    hook = asyncio.create_task(
        bash_hook({"tool_input": tool_input, "cwd": "/work/repo"}, "bash-1", {})
    )
    emitted = await asyncio.wait_for(queue.get(), timeout=5)
    assert isinstance(emitted, PolicyEvaluationRequestEvent)
    # The runner reads the event as JSON, as its stream proxy does.
    event = json.loads(emitted.model_dump_json())
    posted: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"result": "POLICY_ACTION_ALLOW"})

    def harness(request: httpx.Request) -> httpx.Response:
        verdict = json.loads(request.content)
        turn._complete_policy_evaluation(
            verdict["evaluation_id"], PolicyVerdictPayload(action=verdict["action"])
        )
        return httpx.Response(200, json={})

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(server), base_url="http://s"
        ) as server_client,
        httpx.AsyncClient(
            transport=httpx.MockTransport(harness), base_url="http://h"
        ) as harness_client,
    ):
        await _evaluate_policy_via_omnigent(
            server_client=server_client,
            harness_client=harness_client,
            conversation_id="conv_1",
            evaluation_id=event["evaluation_id"],
            phase=event["phase"],
            data=event["data"],
            context=event["context"],
        )
    assert await asyncio.wait_for(hook, timeout=5) == {}
    assert posted == [
        {
            "event": {
                "type": "PHASE_TOOL_CALL",
                "data": {"name": "Bash", "arguments": tool_input},
                "context": {"cwd": "/work/repo"},
            }
        }
    ]
