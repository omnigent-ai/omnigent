"""Drive a long Gemini 4 Carbon session through the real openai-agents SDK.

The executor unit tests fake the SDK runner, so they cannot show that the
installed SDK calls our usage hook and input filter, or that its real
``BadRequestError`` reaches the adapter's classifier. This runs the executor
against the mock LLM server instead.
"""

from __future__ import annotations

import asyncio
import sys
import types
from typing import Any

import httpx
import openai
import pytest

from omnigent.inner.openai_agents_sdk_executor import OpenAIAgentsSDKExecutor
from omnigent.runtime.compaction import _TOOL_RESULT_CLEARED
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from tests.server.integration.test_mock_tool_routing_http import mock_http_url  # noqa: F401

_MODEL = "gemini-4-carbon"
# Routes this test's requests to its own mock queue.
_MATCH = "carbon-long-session-hunt"
_GEMINI_OVERFLOW = (
    "The input token count exceeds the maximum number of tokens allowed (1048576); "
    "input token count: 1051200."
)


def _unmapped(model: str) -> dict[str, object]:
    raise ValueError(f"model {model} is not mapped")


def _tool_call(call_id: str, input_tokens: int) -> dict[str, Any]:
    return {
        "tool_calls": [{"call_id": call_id, "name": "read", "arguments": "{}"}],
        "usage": {"input_tokens": input_tokens},
    }


def _tool_outputs(request: dict[str, Any]) -> dict[str, str]:
    return {
        item["call_id"]: item["output"]
        for item in request["input"]
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    }


async def _run_session(base_url: str) -> tuple[BaseException, list[dict[str, Any]]]:
    """Run one turn of seven tool calls, then the overflow; return the error and requests."""
    async with (
        httpx.AsyncClient(trust_env=False, timeout=10) as http,
        openai.AsyncOpenAI(base_url=f"{base_url}/v1", api_key="mock", max_retries=0) as client,
    ):
        await http.post(f"{base_url}/mock/reset")
        # Six calls already exceed the 5-call recent window, so clearing could show
        # before the 900K bill if the latch fired early.
        responses = [_tool_call(f"c{index}", 1_000) for index in range(6)]
        responses.append(_tool_call("c6", 900_000))
        responses.append({"error": _GEMINI_OVERFLOW, "status_code": 400})
        configured = await http.post(
            f"{base_url}/mock/configure", json={"match": _MATCH, "responses": responses}
        )
        configured.raise_for_status()

        executor = OpenAIAgentsSDKExecutor(client=client, model=_MODEL)

        async def _read(_name: str, _args: dict[str, Any]) -> str:
            return "file contents " * 20

        executor._tool_executor = _read  # type: ignore[assignment]
        tools = [
            {
                "name": "read",
                "description": "Read a file.",
                "parameters": {"type": "object", "properties": {}},
            }
        ]
        with pytest.raises(openai.BadRequestError) as raised:
            async for _event in executor.run_turn(
                [{"role": "user", "content": _MATCH}], tools, "Hunt for bugs."
            ):
                pass
        captured = (await http.get(f"{base_url}/mock/requests")).json()["requests"]
    return raised.value, captured


def test_long_session_clears_stale_tool_output_then_classifies_the_overflow(
    mock_http_url: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No catalog and litellm maps no model, so the window comes from the owned static table.
    monkeypatch.setenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", "1")
    monkeypatch.delenv("AP_CONTEXT_WINDOW_OVERRIDE", raising=False)
    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(get_model_info=_unmapped))

    error, requests = asyncio.run(_run_session(mock_http_url))

    assert len(requests) == 8
    assert _TOOL_RESULT_CLEARED not in _tool_outputs(requests[6]).values()
    last_outputs = _tool_outputs(requests[7])
    assert [
        call_id for call_id, output in last_outputs.items() if output == _TOOL_RESULT_CLEARED
    ] == [
        "c0",
        "c1",
    ]

    adapter = ExecutorAdapter(executor_factory=lambda: None)  # type: ignore[arg-type, return-value]
    assert adapter._build_error_detail(error).code == "context_length_exceeded"
