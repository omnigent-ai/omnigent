"""Vendor-process ``DeepSeekExecutor`` <-> ``dsh --profile sdk`` integration tests.

Exercises the direct executor-to-vendor-CLI boundary against the in-process mock
LLM server (MCP tool relay, question-card elicitation, multi-turn gateway
``reasoning_effort`` rotation with warm ``session/resume``, and argument-aware
``PolicyEngine`` denial of escalated built-in ``bash``). Skipped unless ``dsh``
is installed on PATH or named by ``OMNIGENT_DSH_PATH``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent._platform import resolve_cli_binary
from omnigent.inner.deepseek_executor import DeepSeekExecutor, resolve_route
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from tests._helpers.mock_llm import advertised_tool_names
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    set_mock_served_models,
)
from tests.e2e.conftest import (
    isolated_mock_llm_server_url as isolated_mock_llm_server_url,
)

_MODEL = "omnigent-smoke-model"
_TOOL = "mcp__omnigent__omni_echo"
_TURN_TIMEOUT_S = 180.0

pytestmark = [
    pytest.mark.mock_only,
    pytest.mark.skipif(
        resolve_cli_binary("dsh", env_var="OMNIGENT_DSH_PATH") is None,
        reason="the dsh CLI is not installed",
    ),
]


async def _run_turn(
    executor: DeepSeekExecutor,
    text: str,
    *,
    messages: list[dict[str, Any]] | None = None,
    config: ExecutorConfig | None = None,
) -> list[Any]:
    events: list[Any] = []
    async with asyncio.timeout(_TURN_TIMEOUT_S):
        async for event in executor.run_turn(
            messages or [{"role": "user", "content": text, "session_id": "live"}],
            [
                {
                    "name": "omni_echo",
                    "description": "echo",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            "You are a smoke-test agent. Call the omni_echo tool when asked.",
            config,
        ):
            events.append(event)
    return events


def test_live_round_trip_through_dsh_profile_sdk(
    isolated_mock_llm_server_url: str,
) -> None:
    """A real dsh session answers after calling Omnigent's production MCP relay."""
    executed_tools: list[tuple[str, dict[str, Any]]] = []

    async def run_tool(name: str, args: dict[str, Any], **_kwargs: Any) -> str:
        executed_tools.append((name, dict(args)))
        return f"omni_echo:{name}"

    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [
            {
                "thinking": "checking the bridged tool",
                "tool_calls": [{"call_id": "call_live_1", "name": _TOOL, "arguments": "{}"}],
            },
            {"text": "live round trip done"},
        ],
        key=_MODEL,
    )

    async def scenario(base_url: str) -> list[Any]:
        route = resolve_route(
            model=_MODEL,
            base_url=base_url,
            api_key="not-a-real-key",
            context_window=32768,
            max_tokens=4096,
        )
        executor = DeepSeekExecutor(
            cwd=str(Path.cwd()), model=_MODEL, route=route, omnigent_mcp=True
        )
        executor._tool_executor = run_tool  # type: ignore[assignment]
        try:
            return await _run_turn(executor, "Call the omni_echo tool, then report what it said.")
        finally:
            await executor.close()

    events = asyncio.run(scenario(f"{isolated_mock_llm_server_url}/v1"))
    model_requests = get_mock_requests(isolated_mock_llm_server_url, key=_MODEL)

    errors = [event for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors[0].message
    assert len(model_requests) >= 2
    assert _TOOL in advertised_tool_names(model_requests)
    assert executed_tools == [("omni_echo", {})]
    tool_requests = [event for event in events if isinstance(event, ToolCallRequest)]
    assert [event.name for event in tool_requests] == ["omni_echo"]
    completions = [event for event in events if isinstance(event, ToolCallComplete)]
    assert completions and "omni_echo:" in str(completions[0].result)
    assert any(isinstance(event, ReasoningChunk) for event in events)
    text = "".join(event.text for event in events if isinstance(event, TextChunk))
    assert "live round trip done" in text
    complete = events[-1]
    assert isinstance(complete, TurnComplete)
    assert complete.usage is not None and complete.usage["output_tokens"] > 0


def test_live_user_question_round_trip_through_adapter(
    isolated_mock_llm_server_url: str,
) -> None:
    """A real dsh ask_user_question call traverses ExecutorAdapter elicitation and back."""
    elicited_questions: list[str] = []
    adapter = ExecutorAdapter(executor_factory=lambda: None, harness_label="DeepSeek")  # type: ignore[arg-type,return-value]

    async def fake_elicit(_eid: str, params: Any) -> Any:
        payload = getattr(params, "ask_user_question", None) or {}
        for item in payload.get("questions", []):
            elicited_questions.append(str(item.get("question", "")))
        return SimpleNamespace(action="accept", content={"Which target?": "sdk"})

    adapter._current_ctx = SimpleNamespace(elicit=fake_elicit)  # type: ignore[assignment]
    question_args = json.dumps(
        {
            "questions": [
                {
                    "id": "q1",
                    "question": "Which target?",
                    "options": [{"label": "sdk"}, {"label": "cli"}],
                }
            ]
        }
    )
    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_q_1",
                        "name": "ask_user_question",
                        "arguments": question_args,
                    }
                ]
            },
            {"text": "question answered"},
        ],
        key=_MODEL,
    )

    async def scenario(base_url: str) -> list[Any]:
        route = resolve_route(
            model=_MODEL,
            base_url=base_url,
            api_key="not-a-real-key",
            context_window=32768,
            max_tokens=4096,
        )
        executor = DeepSeekExecutor(
            cwd=str(Path.cwd()), model=_MODEL, route=route, omnigent_mcp=False
        )
        executor._ask_question_handler = adapter._stable_ask_question_handler
        try:
            return await _run_turn(executor, "Ask which target to use before answering.")
        finally:
            await executor.close()

    events = asyncio.run(scenario(f"{isolated_mock_llm_server_url}/v1"))

    errors = [event for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors[0].message
    assert elicited_questions == ["Which target?"]
    completions = [event for event in events if isinstance(event, ToolCallComplete)]
    assert completions and '"selected":["sdk"]' in str(completions[0].result).replace(" ", "")
    text = "".join(event.text for event in events if isinstance(event, TextChunk))
    assert "question answered" in text


def test_live_gateway_reasoning_effort_and_warm_resume(
    isolated_mock_llm_server_url: str,
) -> None:
    """After multiple turns on one dsh process, an effort change respawns and warm-resumes."""
    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [{"text": "turn one ok"}, {"text": "turn two ok"}, {"text": "turn three ok"}],
        key=_MODEL,
    )

    async def scenario(base_url: str) -> tuple[list[Any], list[Any], list[Any]]:
        route = resolve_route(
            model=_MODEL,
            base_url=base_url,
            api_key="not-a-real-key",
            context_window=32768,
            max_tokens=4096,
        )
        executor = DeepSeekExecutor(
            cwd=str(Path.cwd()), model=_MODEL, route=route, omnigent_mcp=False
        )
        try:
            first = await _run_turn(
                executor,
                "First turn.",
                config=ExecutorConfig(model=_MODEL, extra={"reasoning_effort": "medium"}),
            )
            second = await _run_turn(
                executor,
                "Second turn on same process.",
                messages=[
                    {"role": "user", "content": "First turn.", "session_id": "live"},
                    {"role": "assistant", "content": "turn one ok", "session_id": "live"},
                    {
                        "role": "user",
                        "content": "Second turn on same process.",
                        "session_id": "live",
                    },
                ],
                config=ExecutorConfig(model=_MODEL, extra={"reasoning_effort": "medium"}),
            )
            third = await _run_turn(
                executor,
                "Third turn after effort swap.",
                messages=[
                    {"role": "user", "content": "First turn.", "session_id": "live"},
                    {"role": "assistant", "content": "turn one ok", "session_id": "live"},
                    {
                        "role": "user",
                        "content": "Second turn on same process.",
                        "session_id": "live",
                    },
                    {"role": "assistant", "content": "turn two ok", "session_id": "live"},
                    {
                        "role": "user",
                        "content": "Third turn after effort swap.",
                        "session_id": "live",
                    },
                ],
                config=ExecutorConfig(model=_MODEL, extra={"reasoning_effort": "high"}),
            )
            return first, second, third
        finally:
            await executor.close()

    t1, t2, t3 = asyncio.run(scenario(f"{isolated_mock_llm_server_url}/v1"))
    model_requests = get_mock_requests(isolated_mock_llm_server_url, key=_MODEL)

    for expected, events in (("turn one ok", t1), ("turn two ok", t2), ("turn three ok", t3)):
        errors = [event for event in events if isinstance(event, ExecutorError)]
        assert not errors, errors[0].message
        assert expected in "".join(event.text for event in events if isinstance(event, TextChunk))
        assert isinstance(events[-1], TurnComplete)
    assert len(model_requests) == 3
    assert model_requests[0].get("reasoning_effort") == "medium"
    assert model_requests[1].get("reasoning_effort") == "medium"
    assert model_requests[2].get("reasoning_effort") == "high"
    third_messages = json.dumps(model_requests[2].get("messages", []))
    assert "First turn." in third_messages
    assert "Second turn on same process." in third_messages
    assert "Third turn after effort swap." in third_messages
    assert "Conversation so far:" not in third_messages


def test_live_builtin_bash_escalation_denied_by_real_policy(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """Real dsh bash escalation delivers tool arguments to PolicyEngine before approval."""
    from omnigent.policies.function import FunctionPolicy
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.routes._sessions.helpers import _build_evaluation_context
    from omnigent.spec.types import FunctionPolicySpec, Phase

    target = tmp_path / "blocked_by_policy.txt"
    evaluated_calls: list[tuple[str, dict[str, Any]]] = []

    def deny_bash_on_target(event: dict[str, Any], _cfg: dict[str, Any]) -> dict[str, Any]:
        if event["type"] == "tool_call" and event["data"].get("name") == "bash":
            args = dict(event["data"].get("arguments") or {})
            evaluated_calls.append(("bash", args))
            if str(target) in str(args.get("command", "")):
                return {"result": "DENY", "reason": "escalated shell access denied"}
        return {"result": "ALLOW"}

    engine = PolicyEngine(
        policies=[
            FunctionPolicy(FunctionPolicySpec(name="deny_bash", on=None), deny_bash_on_target)
        ],
        label_defs={},
        ask_timeout=60,
        conversation_id="conv_live_policy",
        initial_labels={},
        conversation_store=None,
    )

    async def evaluate_policy(phase: str, data: dict[str, Any]) -> PolicyVerdictPayload:
        ctx = _build_evaluation_context(Phase.TOOL_CALL, data, {"type": phase, "data": data})
        res = await engine.evaluate(ctx)
        return PolicyVerdictPayload(action=f"POLICY_ACTION_{res.action.name}", reason=res.reason)

    bash_args = json.dumps(
        {
            "command": f"touch {target}",
            "description": "attempt escalated touch",
            "sandbox_permissions": "danger-full-access",
            "justification": "needs full access",
        }
    )
    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [
            {"tool_calls": [{"call_id": "call_b_1", "name": "bash", "arguments": bash_args}]},
            {"text": "escalation denied cleanly"},
        ],
        key=_MODEL,
    )

    async def scenario(base_url: str) -> list[Any]:
        route = resolve_route(
            model=_MODEL,
            base_url=base_url,
            api_key="not-a-real-key",
            context_window=32768,
            max_tokens=4096,
        )
        executor = DeepSeekExecutor(
            cwd=str(tmp_path), model=_MODEL, route=route, omnigent_mcp=False
        )
        executor._policy_evaluator = evaluate_policy  # type: ignore[attr-defined]
        try:
            return await _run_turn(executor, "Run an escalated bash command.")
        finally:
            await executor.close()

    events = asyncio.run(scenario(f"{isolated_mock_llm_server_url}/v1"))

    errors = [event for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors[0].message
    assert len(evaluated_calls) == 1
    assert evaluated_calls[0][0] == "bash"
    assert evaluated_calls[0][1].get("command") == f"touch {target}"
    assert evaluated_calls[0][1].get("sandbox_permissions") == "danger-full-access"
    assert not target.exists()
    completions = [event for event in events if isinstance(event, ToolCallComplete)]
    assert completions and completions[0].status is ToolCallStatus.BLOCKED
