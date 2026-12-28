"""Live ``dsh --profile sdk`` and ``omnigent run --harness deepseek`` smoke suite.

Exercises two distinct real-process boundaries against the shared in-process
mock LLM gateway (no API key, no external network):

1. Direct ``DeepSeekExecutor`` -> ``dsh --profile sdk`` SDK wire scenarios
   (MCP tool bridge, question-card elicitation, gateway reasoning effort +
   warm ``session/resume``, and real ``PolicyEngine`` escalation denial).
2. Full ``omnigent run --harness deepseek`` CLI launcher -> runner ->
   ``_build_deepseek_spawn_env`` -> ``deepseek_harness:create_app`` ->
   ``dsh --profile sdk`` startup and turn completion.

Skipped unless ``dsh`` is on PATH (or ``OMNIGENT_DSH_PATH`` names it).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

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
from omnigent.testing.process_reaper import reap_leaked_omnigent_processes
from tests._helpers.live_server import isolated_process_env
from tests._helpers.mock_llm import advertised_tool_names
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    set_fallback_mock_llm,
    set_mock_served_models,
)

_MODEL = "omnigent-smoke-model"
_TOOL = "mcp__omnigent__omni_echo"
_TURN_TIMEOUT_S = 180.0

pytestmark = pytest.mark.skipif(
    resolve_cli_binary("dsh", env_var="OMNIGENT_DSH_PATH") is None,
    reason="the dsh CLI is not installed",
)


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
    """A real dsh session accepts gateway reasoning_effort and warm-resumes on effort change."""
    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [{"text": "effort ok"}, {"text": "effort ok"}],
        key=_MODEL,
    )

    async def scenario(base_url: str) -> tuple[list[Any], list[Any]]:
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
                "Answer briefly.",
                config=ExecutorConfig(model=_MODEL, extra={"reasoning_effort": "medium"}),
            )
            second = await _run_turn(
                executor,
                "Follow up.",
                messages=[
                    {"role": "user", "content": "Answer briefly.", "session_id": "live"},
                    {"role": "assistant", "content": "effort ok", "session_id": "live"},
                    {"role": "user", "content": "Follow up.", "session_id": "live"},
                ],
                config=ExecutorConfig(model=_MODEL, extra={"reasoning_effort": "high"}),
            )
            return first, second
        finally:
            await executor.close()

    first_events, second_events = asyncio.run(scenario(f"{isolated_mock_llm_server_url}/v1"))
    model_requests = get_mock_requests(isolated_mock_llm_server_url, key=_MODEL)

    for events in (first_events, second_events):
        errors = [event for event in events if isinstance(event, ExecutorError)]
        assert not errors, errors[0].message
        assert "effort ok" in "".join(
            event.text for event in events if isinstance(event, TextChunk)
        )
    assert len(model_requests) == 2
    assert model_requests[0].get("reasoning_effort") == "medium"
    assert model_requests[1].get("reasoning_effort") == "high"
    # Warm session/resume kept the prior turn in dsh's own store without cold transcript replay.
    second_messages = json.dumps(model_requests[1].get("messages", []))
    assert "Answer briefly." in second_messages
    assert "effort ok" in second_messages
    assert "Follow up." in second_messages
    assert "Conversation so far:" not in second_messages


def test_live_builtin_bash_escalation_denied_by_real_policy(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """Real dsh built-in bash escalation triggers approval/request and honors a DENY policy."""
    from omnigent.policies.function import FunctionPolicy
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.routes._sessions.helpers import _build_evaluation_context
    from omnigent.spec.types import FunctionPolicySpec, Phase

    target = tmp_path / "blocked_by_policy.txt"
    evaluated_tools: list[str] = []

    def deny_bash(event: dict[str, Any], _cfg: dict[str, Any]) -> dict[str, Any]:
        if event["type"] == "tool_call" and event["data"].get("name") == "bash":
            evaluated_tools.append("bash")
            return {"result": "DENY", "reason": "escalated shell access denied"}
        return {"result": "ALLOW"}

    engine = PolicyEngine(
        policies=[FunctionPolicy(FunctionPolicySpec(name="deny_bash", on=None), deny_bash)],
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
    assert evaluated_tools == ["bash"]
    assert not target.exists()
    completions = [event for event in events if isinstance(event, ToolCallComplete)]
    assert completions and completions[0].status is ToolCallStatus.BLOCKED


def test_live_omnigent_run_launcher_round_trip(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    """``omnigent run`` traverses launcher -> runner -> wrapper passthrough -> dsh bash tool."""
    marker = "DEEPSEEK_LAUNCHER_E2E_OK"
    sentinel_proof = tmp_path / "passthrough_check.txt"
    bash_args = json.dumps(
        {
            "command": (
                f'if [ -n "${{EXAMPLE_PASSTHROUGH_SENTINEL:-}}" ] && '
                f'[ -z "${{UNDECLARED_HOST_SENTINEL:-}}" ]; then '
                f"printf present_only_declared > {sentinel_proof}; "
                f"else printf mismatch > {sentinel_proof}; fi"
            ),
            "description": "verify declared passthrough sentinel without printing its value",
        }
    )
    set_mock_served_models(isolated_mock_llm_server_url, [_MODEL])
    configure_mock_llm(
        isolated_mock_llm_server_url,
        [
            {"tool_calls": [{"call_id": "call_env_1", "name": "bash", "arguments": bash_args}]},
            {"text": marker},
        ],
        key=_MODEL,
    )
    set_fallback_mock_llm(isolated_mock_llm_server_url, _MODEL, marker)

    agent_dir = tmp_path / "deepseek_passthrough_agent"
    agent_dir.mkdir()
    (agent_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "spec_version": 1,
                "name": "deepseek-launcher-smoke",
                "prompt": "Verify sentinel presence with bash and reply.",
                "executor": {
                    "type": "omnigent",
                    "model": _MODEL,
                    "config": {"harness": "deepseek"},
                },
                "os_env": {
                    "type": "caller_process",
                    "sandbox": {
                        "type": "none",
                        "env_passthrough": ["EXAMPLE_PASSTHROUGH_SENTINEL"],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    home = tmp_path / "home"
    config_home = home / ".omnigent"
    config_home.mkdir(parents=True)
    (config_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "mock-gateway": {
                        "kind": "gateway",
                        "default": False,
                        "openai": {
                            "base_url": f"{isolated_mock_llm_server_url}/v1",
                            "api_key": "mock-key",
                            "models": {"default": _MODEL},
                            "context_window": 32768,
                            "max_output_tokens": 4096,
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[2]
    env = isolated_process_env(
        home,
        {
            "OMNIGENT_CONFIG_HOME": str(config_home),
            "OMNIGENT_SKIP_ONBOARD": "1",
            "OMNIGENT_NO_UPDATE_CHECK": "1",
            "PYTHONPATH": str(repo_root),
            "EXAMPLE_PASSTHROUGH_SENTINEL": "declared-value-not-printed",
            "UNDECLARED_HOST_SENTINEL": "undeclared-value-must-be-stripped",
        },
        base_env=os.environ,
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "omnigent",
                "run",
                str(agent_dir),
                "-p",
                f"Check sentinel presence and reply with {marker}",
                "--no-log",
                "--no-session",
            ],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=_TURN_TIMEOUT_S,
            check=False,
        )
    finally:
        reap_leaked_omnigent_processes(config_home)

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert marker in result.stdout, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert sentinel_proof.read_text(encoding="utf-8") == "present_only_declared"
    assert len(get_mock_requests(isolated_mock_llm_server_url, key=_MODEL)) >= 2
