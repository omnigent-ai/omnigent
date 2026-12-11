"""claude-sdk keeps Claude Code's MCP tool search when the runner opts a generic gateway in."""

from __future__ import annotations

import contextlib
import json
import shutil
import uuid
from collections.abc import Callable, Iterator

import httpx
import pytest

from tests.e2e.conftest import (
    _live_runner_state,
    create_runner_bound_session,
    get_mock_message_requests,
    poll_session_until_terminal,
    register_inline_agent,
    reset_mock_llm,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

pytestmark = pytest.mark.skipif(shutil.which("claude") is None, reason="needs the claude CLI")

_MODEL = "claude-sonnet-4-6"


@pytest.fixture
def runner_exports_use_gateway(restart_live_runner: Callable[[], None]) -> Iterator[None]:
    runner_env = _live_runner_state["env"]
    previous = runner_env.get("CLAUDE_CODE_USE_GATEWAY")
    if previous == "1":
        yield
        return
    runner_env["CLAUDE_CODE_USE_GATEWAY"] = "1"
    try:
        restart_live_runner()
        yield
    finally:
        if previous is None:
            runner_env.pop("CLAUDE_CODE_USE_GATEWAY", None)
        else:
            runner_env["CLAUDE_CODE_USE_GATEWAY"] = previous
        restart_live_runner()


def test_runner_gateway_opt_in_defers_mcp_tools_on_generic_gateway(
    http_client: httpx.Client,
    live_runner_id: str,
    isolated_mock_llm_server_url: str,
    runner_exports_use_gateway: None,
) -> None:
    reset_mock_llm(isolated_mock_llm_server_url)
    set_fallback_mock_llm(isolated_mock_llm_server_url, key="default", text="GATEWAY_OK")
    agent_name = register_inline_agent(
        http_client,
        name=f"sdk-tool-search-{uuid.uuid4().hex[:6]}",
        harness="claude-sdk",
        model=_MODEL,
        profile="",
        prompt="You are a helpful assistant. Answer the user directly.",
        mock_llm_base_url=isolated_mock_llm_server_url,
    )
    session_id = create_runner_bound_session(
        http_client, agent_name=agent_name, runner_id=live_runner_id
    )
    print(f"session_id={session_id}")
    try:
        response_id = send_user_message_to_session(
            http_client, session_id=session_id, content="hello"
        )
        body = poll_session_until_terminal(
            http_client, session_id=session_id, response_id=response_id, timeout=180
        )
    finally:
        with contextlib.suppress(httpx.HTTPError):
            http_client.delete(f"/v1/sessions/{session_id}", timeout=30.0)
    assert body["status"] == "completed", body.get("error")

    requests = [
        entry
        for entry in get_mock_message_requests(isolated_mock_llm_server_url)
        if isinstance(entry["body"], dict) and entry["body"].get("tools")
    ]
    assert requests, "no Anthropic Messages request with tools reached the gateway"
    first = requests[0]
    tool_names = [tool.get("name") for tool in first["body"]["tools"]]
    inline_mcp_tools = [name for name in tool_names if str(name).startswith("mcp__")]
    summary = {
        "betas": first["betas"],
        "tools": tool_names,
        "mcp_tools_with_input_schema": sum(
            1
            for tool in first["body"]["tools"]
            if str(tool.get("name")).startswith("mcp__") and tool.get("input_schema")
        ),
        "body_bytes": len(json.dumps(first["body"])),
    }
    print(f"first_tools_request={json.dumps(summary)}")
    assert not inline_mcp_tools, (
        f"{len(inline_mcp_tools)} MCP tool schemas were sent inline instead of behind "
        f"tool search; betas={first['betas']}; first tools: {inline_mcp_tools[:5]}"
    )
    assert "ToolSearch" in tool_names, f"ToolSearch missing from the request: {tool_names}"
    assert any(beta.startswith("advanced-tool-use-") for beta in first["betas"]), (
        f"tool search beta missing from the request: {first['betas']}"
    )
