"""A CLI-inherited MCP server receives the user's non-default form answer."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import pytest

from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
from omnigent.inner.executor import ExecutorError, TurnComplete
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from tests.e2e.conftest import configure_mock_llm, get_mock_message_requests
from tests.e2e.test_mcp_elicitation_user_answer import _ELICITATION_MCP_SERVER


@pytest.mark.timeout(120)
@pytest.mark.parametrize("schema_kind", ["enum", "titled"])
async def test_external_mcp_elicitation_reaches_the_user(
    isolated_mock_llm_server_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schema_kind: str,
) -> None:
    token = uuid.uuid4().hex[:8]
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    fixture = (
        _ELICITATION_MCP_SERVER
        if schema_kind == "enum"
        else Path(__file__).resolve().parents[1]
        / "tools/fixtures/elicitation_titled_mcp_server.py"
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "fixture": {
                        "type": "stdio",
                        "command": sys.executable,
                        "args": [str(fixture)],
                    }
                }
            }
        )
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", isolated_mock_llm_server_url)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    monkeypatch.setenv("OMNIGENT_CLAUDE_SDK_NO_SANDBOX", "1")
    configure_mock_llm(
        isolated_mock_llm_server_url, [{"text": "Ready."}] * 3, match=f"boot-{token}"
    )
    questions: list[ElicitationRequestParams] = []

    async def answer(elicitation_id: str, params: ElicitationRequestParams) -> ElicitationResult:
        assert elicitation_id.startswith("elicit_")
        questions.append(params)
        content = (
            {"answer": "prod"}
            if schema_kind == "enum"
            else {
                "channels": ["alpha", "gamma"],
                "tier": "pro",
                "enabled": False,
                "count": 0,
                "note": "",
            }
        )
        return ElicitationResult(action="accept", content=content)

    executor = ClaudeSDKExecutor(
        cwd=str(workspace),
        model="claude-sonnet-4-20250514",
        permission_mode="bypassPermissions",
        api_key_helper="printf %s mock-key",
    )
    executor._form_elicitation_handler = answer
    try:
        boot = [{"role": "user", "content": f"boot-{token}", "session_id": token}]
        boot_events = [event async for event in executor.run_turn(boot, [], "")]
        assert not [event for event in boot_events if isinstance(event, ExecutorError)]
        async with asyncio.timeout(30):
            while True:
                status = await executor._clients[token].client.get_mcp_status()
                if any(
                    server["name"] == "fixture" and server["status"] == "connected"
                    for server in status["mcpServers"]
                ):
                    break
                await asyncio.sleep(0.1)
        configure_mock_llm(
            isolated_mock_llm_server_url,
            [
                {
                    "tool_calls": [
                        {
                            "name": "mcp__fixture__deploy"
                            if schema_kind == "enum"
                            else "mcp__fixture__select",
                            "arguments": "{}",
                            "call_id": f"call_{token}",
                        }
                    ]
                },
                {"text": "External tool finished."},
            ],
            match=f"deploy-{token}",
        )
        async with asyncio.timeout(45):
            events = [
                event
                async for event in executor.run_turn(
                    [
                        *boot,
                        {"role": "assistant", "content": "Ready."},
                        {"role": "user", "content": f"deploy-{token}", "session_id": token},
                    ],
                    [],
                    "",
                )
            ]
        assert not [event for event in events if isinstance(event, ExecutorError)]
        assert any(isinstance(event, TurnComplete) for event in events)
        [question] = questions
        assert question.requestedSchema is not None
        if schema_kind == "enum":
            assert question.requestedSchema["properties"]["answer"]["enum"] == [
                "dev",
                "staging",
                "prod",
            ]
        else:
            assert (
                question.requestedSchema["properties"]["channels"]["items"]["anyOf"][2]["const"]
                == "gamma"
            )
        outputs = [
            block
            for request in get_mock_message_requests(isolated_mock_llm_server_url)
            for message in request["body"].get("messages", [])
            for block in message.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        expected = (
            "elicit_answer:prod"
            if schema_kind == "enum"
            else "titled_answer:accept:['alpha', 'gamma']:pro:False:0:''"
        )
        assert any(expected in str(block.get("content", "")) for block in outputs), outputs
    finally:
        await executor.close()
