"""Exercise JSON tool outputs through the adapter and SDK conversion."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from omnigent.inner.executor import ToolCallStatus, classify_tool_result
from omnigent.inner.openai_agents_sdk_executor import OpenAIAgentsSDKExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from tests._image_fixtures import _TINY_PNG_BASE64


class _DispatchCtx:
    """Stand-in for ``TurnContext`` that answers ``dispatch_tool`` with a canned result.

    Only the surface ``_bridge_one_dispatch`` reads is implemented, so a call to
    anything else fails loudly instead of returning a MagicMock.
    """

    def __init__(self, *, output: str | None = None, error: BaseException | None = None) -> None:
        self.response_id = "resp_openai_tool_output"
        self._output = output
        self._error = error

    async def dispatch_tool(self, *, call_id: str, name: str, arguments: str, agent: str) -> str:
        if self._error is not None:
            raise self._error
        assert self._output is not None, "test must give the ctx an output or an error"
        return self._output


async def _tool_turn(
    tool_executor: Callable[[str, dict[str, Any]], Awaitable[Any]] | None,
    *,
    tool_name: str = "sys_space_read",
) -> tuple[Any, str]:
    """Run one FunctionTool callback and return ``(callback value, model text)``.

    The callback value is what the SDK keeps on the tool-output item for classification;
    the model text is that value after the SDK's own conversion to a function-call output.
    """
    from agents.items import ItemHelpers
    from openai.types.responses import ResponseFunctionToolCall

    from omnigent.inner.openai_agents_sdk_executor import _ensure_agents_sdk

    executor = OpenAIAgentsSDKExecutor(client=object())
    executor._tool_executor = tool_executor  # type: ignore[assignment]
    tools = executor._build_tools(
        _ensure_agents_sdk(),
        [
            {
                "name": tool_name,
                "description": "Read a space.",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    )
    # The bridge ignores the SDK's ToolContext, so None stands in for it.
    value = await tools[0].on_invoke_tool(None, "{}")  # type: ignore[arg-type]
    call = ResponseFunctionToolCall(
        arguments="{}", call_id="call_model_text", name=tool_name, type="function_call"
    )
    item: Any = ItemHelpers.tool_call_output_item(call, value)
    text = item["output"]
    assert isinstance(text, str), f"model must receive text, got {type(text).__name__}"
    return value, text


async def _bridge_turn(ctx: _DispatchCtx, *, tool_name: str = "sys_space_read") -> tuple[Any, str]:
    """Run one tool call through the adapter's stable bridge, as ``run_turn`` installs it."""
    executor = OpenAIAgentsSDKExecutor(client=object())
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "agent"
    return await _tool_turn(adapter._stable_tool_executor, tool_name=tool_name)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_dict_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(output='{"space": {"read": true, "title": null}, "next_cursor": null}')

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"space": {"read": true, "title": null}, "next_cursor": null}'


def test_error_result_reaches_model_as_json_and_classifies_as_error() -> None:
    ctx = _DispatchCtx(error=RuntimeError("space is locked"))

    value, text = _run(_bridge_turn(ctx))
    classification = classify_tool_result(value)

    assert text == '{"error": "space is locked"}'
    assert classification.status == ToolCallStatus.ERROR
    assert classification.error == "space is locked"


def test_non_json_output_is_wrapped_as_json_result() -> None:
    # Matches the other native harnesses: text that is not JSON is wrapped as {"result": ...}.
    ctx = _DispatchCtx(output="listing complete")

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"result": "listing complete"}'


def test_list_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(output='[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]')

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"result": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}'


def test_dict_with_type_key_stays_json_text() -> None:
    # The SDK converts dicts shaped like its own text/image parts into structured parts.
    # The model must instead get the tool's own JSON, unchanged.
    ctx = _DispatchCtx(output='{"type": "text", "text": "hi"}')

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"type": "text", "text": "hi"}'


def test_string_callback_value_passes_through_unchanged() -> None:
    async def raw_text_executor(tool_name: str, args: dict[str, Any]) -> str:
        return "already text, not JSON"

    value, text = _run(_tool_turn(raw_text_executor))

    assert value == "already text, not JSON"
    assert text == "already text, not JSON"


@pytest.mark.parametrize(
    ("is_error", "text", "expected_status", "expected_error"),
    [
        pytest.param(
            True,
            "capture failed",
            ToolCallStatus.ERROR,
            "capture failed",
            id="error-flag",
        ),
        pytest.param(
            False,
            '{"error": "example"}',
            ToolCallStatus.SUCCESS,
            "",
            id="success-with-error-looking-text",
        ),
    ],
)
def test_image_result_reaches_model_as_json_and_keeps_its_classification(
    is_error: bool,
    text: str,
    expected_status: ToolCallStatus,
    expected_error: str,
) -> None:
    # Keep the envelope marker so explicit image error flags control classification.
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": text},
            {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
        ],
        is_error=is_error,
    )
    ctx = _DispatchCtx(output=output)

    value, model_text = _run(_bridge_turn(ctx))
    classification = classify_tool_result(value)

    assert model_text == output
    assert classification.status == expected_status
    assert classification.error == expected_error


def test_missing_tool_executor_reaches_model_as_json() -> None:
    _, text = _run(_tool_turn(None))

    assert text == '{"error": "No tool executor for \'sys_space_read\'"}'


def test_non_ascii_result_reaches_model_unescaped() -> None:
    # Python's repr showed non-ASCII text as-is, so JSON must not turn it into \u escapes.
    async def unicode_executor(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"title": "café 東京"}

    _, text = _run(_tool_turn(unicode_executor))

    assert text == '{"title": "café 東京"}'


def test_adapter_bridge_still_returns_dict_for_other_harnesses() -> None:
    # The conversion belongs to the openai-agents tool contract. The shared bridge keeps
    # returning the dict that the other harnesses serialize themselves.
    adapter = ExecutorAdapter(executor_factory=lambda: OpenAIAgentsSDKExecutor(client=object()))
    adapter._current_ctx = _DispatchCtx(output='{"space": {"read": true}}')  # type: ignore[assignment]
    adapter._current_agent = "agent"

    result = _run(adapter._stable_tool_executor("sys_space_read", {}))

    assert result == {"space": {"read": True}}


@pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("bwrap") is None,
    reason="requires Linux and bwrap",
)
async def test_real_sdk_dispatches_only_policy_allowed_sandboxed_file_tools(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Script inference, retaining real SDK, scaffold, policy and file-tool boundaries."""
    import agents
    import httpx
    import psutil
    from openai import AsyncOpenAI

    from omnigent.inner import os_env as os_env_module
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.executor import ToolCallComplete
    from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment
    from omnigent.policies.function import resolve_function_policy
    from omnigent.policies.types import EvaluationContext
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload, TurnContext
    from omnigent.runtime.policies import _enforce_policy
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.schemas import (
        CreateResponseRequest,
        OutputItemDoneEvent,
        PolicyEvaluationRequestEvent,
    )
    from omnigent.spec.types import (
        FunctionPolicySpec,
        FunctionRef,
        Phase,
        PhaseSelector,
        PolicyAction,
    )
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.os_env import SysOsEditTool, SysOsReadTool, SysOsWriteTool
    from tests._helpers.polling import poll_until_async
    from tests.server.integration.mock_llm_server import sse_text_response, sse_tool_call_response

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    brief = tmp_path / "brief.txt"
    brief_text = "The sample export is ready. Reference phrase: violet fern compass.\n"
    brief.write_text(brief_text)
    note = "Sample export ready; reference: violet fern compass.\n"
    environment = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(
                type="linux_bwrap",
                read_paths=[str(brief)],
                write_paths=["."],
                allow_network=False,
            ),
        )
    )
    assert isinstance(environment, CallerProcessOSEnvironment)
    tools = {
        tool.name(): tool for tool in (SysOsReadTool(environment), SysOsWriteTool(environment))
    }
    # Advertising edit lets server policy deny a real SDK call; no edit handler is registered.
    schemas = [tool.get_schema() for tool in tools.values()] + [SysOsEditTool.get_schema()]
    calls = [
        ("sys_os_read", {"path": str(brief)}),
        ("sys_os_edit", {"path": str(brief), "oldText": "ready", "newText": "changed"}),
        ("sys_os_write", {"path": "result.txt", "content": note}),
    ]
    replies = [
        sse_tool_call_response(
            [{"call_id": f"call_{index}", "name": name, "arguments": json.dumps(arguments)}]
        )
        for index, (name, arguments) in enumerate(calls)
    ] + [sse_text_response("Created result.txt.", stream=True)]
    requests: list[dict[str, Any]] = []

    def receive(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/responses"
        requests.append(json.loads(request.content))
        assert len(requests) <= len(replies), "unexpected inference request or retry"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=replies[len(requests) - 1].encode(),
        )

    # The actual SDK session store and model transport are both private to this test.
    monkeypatch.setattr(
        agents, "SQLiteSession", partial(agents.SQLiteSession, db_path=tmp_path / "sdk.db")
    )
    for suffix in ("API_KEY", "GATEWAY_AUTH_COMMAND", "GATEWAY_BASE_URL", "MODEL"):
        monkeypatch.setenv(f"HARNESS_OPENAI_AGENTS_{suffix}", "synthetic-sentinel")
    spawned: list[Any] = []
    descendants: list[psutil.Process] = []
    real_popen = os_env_module.subprocess.Popen

    def observe_spawn(argv: list[str], **kwargs: Any) -> Any:
        if "omnigent.inner.os_env" in argv:
            assert Path(argv[0]).name == "bwrap"
            assert "--unshare-net" in argv
            assert not any(name.startswith("HARNESS_OPENAI_AGENTS_") for name in kwargs["env"])
            process = real_popen(argv, **kwargs)
            spawned.append(process)
            return process
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(os_env_module.subprocess, "Popen", observe_spawn)
    store = SqlAlchemyConversationStore(db_uri)
    conversation_id = store.create_conversation().id
    policy = resolve_function_policy(
        FunctionPolicySpec(
            name="file_tools_only",
            on=[PhaseSelector(phase=Phase.TOOL_CALL)],
            function=FunctionRef(
                path="omnigent.policies.builtins.cel.cel_policy",
                arguments={
                    "expression": 'event.type != "tool_call" || '
                    'event.data.name in ["sys_os_read", "sys_os_write"] '
                    '? {"result": "ALLOW"} : {"result": "DENY"}',
                    "reason": "Only read and write file tools are permitted.",
                },
            ),
        )
    )
    engine = PolicyEngine(
        policies=[policy],
        label_defs={},
        ask_timeout=1,
        conversation_id=conversation_id,
        initial_labels={},
        conversation_store=store,
    )
    client = AsyncOpenAI(
        api_key="mock-key",
        base_url="http://model.example.test/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(receive)),
    )
    executor = OpenAIAgentsSDKExecutor(client=client, model="mock-model")
    completed: list[ToolCallComplete] = []
    real_run_turn = executor.run_turn

    async def observe_turn(*args: Any, **kwargs: Any) -> Any:
        async for event in real_run_turn(*args, **kwargs):
            if isinstance(event, ToolCallComplete):
                completed.append(event)
            yield event

    monkeypatch.setattr(executor, "run_turn", observe_turn)
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    ctx = TurnContext("resp_file_tools", queue, asyncio.Event(), session_id=conversation_id)
    request = CreateResponseRequest(
        model="file-tool-fixture",
        input="Read the synthetic brief and write a short note in result.txt.",
        tools=schemas,
    )
    task = asyncio.create_task(adapter.run_turn(request, ctx))
    task.add_done_callback(lambda _: queue.put_nowait(None))
    dispatched: list[str] = []
    try:
        async with asyncio.timeout(20):
            while (event := await queue.get()) is not None:
                if isinstance(event, PolicyEvaluationRequestEvent):
                    verdict = await _enforce_policy(
                        engine,
                        EvaluationContext(
                            phase=Phase[event.phase.removeprefix("PHASE_")], content=event.data
                        ),
                    )
                    assert ctx._complete_policy_evaluation(
                        event.evaluation_id,
                        PolicyVerdictPayload(
                            action=f"POLICY_ACTION_{verdict.action.name}", reason=verdict.reason
                        ),
                    )
                elif (
                    isinstance(event, OutputItemDoneEvent)
                    and event.item.get("status") == "action_required"
                ):
                    item = event.item
                    name = item["name"]
                    dispatched.append(name)
                    verdict = await _enforce_policy(
                        engine,
                        EvaluationContext(
                            phase=Phase.TOOL_CALL,
                            content={"name": name, "arguments": json.loads(item["arguments"])},
                            tool_name=name,
                        ),
                    )
                    if verdict.action == PolicyAction.DENY:
                        # Script this denial envelope; live server formatting
                        # is outside this SDK classification scenario.
                        output = json.dumps({"blocked": True, "reason": verdict.reason})
                    else:
                        assert verdict.action == PolicyAction.ALLOW
                        output = await asyncio.to_thread(
                            tools[name].invoke,
                            item["arguments"],
                            ToolContext(
                                task_id="synthetic",
                                agent_id="file-tool-fixture",
                                workspace=workspace,
                            ),
                        )
                        for process in spawned:
                            descendants.extend(
                                psutil.Process(process.pid).children(recursive=True)
                            )
                    assert ctx._complete_tool(item["call_id"], output)
            await task
        assert dispatched == [name for name, _ in calls]
        assert [(event.name, event.status) for event in completed] == [
            ("sys_os_read", ToolCallStatus.SUCCESS),
            ("sys_os_edit", ToolCallStatus.BLOCKED),
            ("sys_os_write", ToolCallStatus.SUCCESS),
        ]
        assert completed[1].error == "Only read and write file tools are permitted."
        assert len(requests) == 4
        assert brief_text.strip() in json.dumps(requests[1]["input"])
        assert brief.read_text() == brief_text
        assert list(workspace.iterdir()) == [workspace / "result.txt"]
        assert (workspace / "result.txt").read_text() == note
        assert len(spawned) == 1
        assert environment.sandbox.backend_type == "linux_bwrap"
    finally:
        ctx._cancel_pending()
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        finally:
            try:
                await asyncio.wait_for(adapter.on_shutdown(), 5)
            finally:
                try:
                    await asyncio.wait_for(asyncio.to_thread(environment.close), 5)
                finally:
                    await asyncio.wait_for(client.close(), 5)
        assert all(process.poll() is not None for process in spawned)

        def descendant_has_exited(child: psutil.Process) -> bool:
            try:
                return not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
            except psutil.NoSuchProcess:
                return True

        await poll_until_async(
            lambda: all(descendant_has_exited(child) for child in descendants),
            timeout_s=3,
        )
        assert not ctx._pending_tool_calls
        assert not ctx._pending_policy_evaluations
