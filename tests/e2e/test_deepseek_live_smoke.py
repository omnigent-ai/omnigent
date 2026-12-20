"""Live round trip through a real ``dsh --profile sdk``, with no API key.

The executor spawns the installed ``dsh`` binary, the session overlay points it
at a loopback OpenAI-compatible server and declares a stdio MCP server, and the
scripted model asks for the bridged tool. Nothing leaves the machine.

Skipped unless ``dsh`` is on PATH (or ``OMNIGENT_DSH_PATH`` names it).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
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
    TurnComplete,
)

from ._deepseek_mock_openai import MockOpenAIServer

_MODEL = "omnigent-smoke-model"
_MCP_SERVER_NAME = "omnitest"
_TOOL = f"mcp__{_MCP_SERVER_NAME}__omni_echo"
_TURN_TIMEOUT_S = 180.0

pytestmark = pytest.mark.skipif(
    resolve_cli_binary("dsh", env_var="OMNIGENT_DSH_PATH") is None,
    reason="the dsh CLI is not installed",
)


def _mcp_rows() -> list[dict[str, Any]]:
    """The overlay row for the stdio MCP server beside this test."""
    script = Path(__file__).with_name("_deepseek_mock_mcp.py")
    return [
        {
            "id": f"mcp-server-{_MCP_SERVER_NAME}",
            "name": "@deepseek-ai/dsh-mcp-manager/server",
            "config": {
                "serverName": _MCP_SERVER_NAME,
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-I", str(script)],
                "env": {"PYTHONUNBUFFERED": "1"},
            },
        }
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
            [{"name": "omni_echo", "description": "echo", "parameters": {}}],
            "You are a smoke-test agent. Call the omni_echo tool when asked.",
            config,
        ):
            events.append(event)
    return events


def test_live_round_trip_through_dsh_profile_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real dsh session answers, after calling the bridged MCP tool."""
    approvals: list[str] = []

    async def approve(tool_name: str, _payload: dict[str, Any]) -> bool:
        approvals.append(tool_name)
        return True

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
        executor._elicitation_handler = approve  # type: ignore[assignment]
        # The session overlay carries the MCP server instead of Omnigent's own
        # relay, so the smoke needs no runner process.
        monkeypatch.setattr(executor, "_mcp_servers", lambda _tools: [], raising=True)
        original = executor._ensure_session

        async def ensure_with_mcp(**kwargs: Any) -> Any:
            monkeypatch.setattr(
                "omnigent.inner.deepseek_executor.mcp_server_rows",
                lambda _servers: _mcp_rows(),
                raising=True,
            )
            return await original(**kwargs)

        monkeypatch.setattr(executor, "_ensure_session", ensure_with_mcp, raising=True)
        try:
            return await _run_turn(executor, "Call the omni_echo tool, then report what it said.")
        finally:
            await executor.close()

    with MockOpenAIServer(model=_MODEL, answer="live round trip done", tool_name=_TOOL) as server:
        events = asyncio.run(scenario(server.base_url))
        model_requests = list(server.requests)

    errors = [event for event in events if isinstance(event, ExecutorError)]
    assert not errors, errors[0].message
    # The real harness reached the loopback model at least twice: the tool turn
    # and the answer turn.
    assert len(model_requests) >= 2
    # It advertised the bridged MCP tool to the model.
    advertised = {
        tool.get("function", {}).get("name")
        for request in model_requests
        for tool in request.get("tools", [])
    }
    assert _TOOL in advertised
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
    # Every approval the harness asked for was answered through the card.
    assert all(name for name in approvals)


def test_live_gateway_reasoning_effort_and_warm_resume() -> None:
    """A real dsh session accepts gateway reasoning_effort and warm-resumes on effort change."""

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

    with MockOpenAIServer(model=_MODEL, answer="effort ok", tool_name=None) as server:
        first_events, second_events = asyncio.run(scenario(server.base_url))
        model_requests = list(server.requests)

    for events in (first_events, second_events):
        errors = [event for event in events if isinstance(event, ExecutorError)]
        assert not errors, errors[0].message
    assert len(model_requests) == 2
    assert model_requests[0].get("reasoning_effort") == "medium"
    assert model_requests[1].get("reasoning_effort") == "high"
    # Warm session/resume kept the prior turn in dsh's own store without cold transcript replay.
    second_messages = json.dumps(model_requests[1].get("messages", []))
    assert "Conversation so far:" not in second_messages
