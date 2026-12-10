"""Antigravity's ACP extension against agy's wire shapes and its credential setup."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.antigravity_native import credentials as credentials_module
from omnigent.harnesses.antigravity_native.credentials import AntigravityCredentials
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.antigravity_acp import ANTIGRAVITY_ACP_EXTENSION, configure_antigravity_acp
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import ExecutorError, TextChunk, ToolCallRequest, TurnComplete

# Replays the frames `agy acp` 1.5.27 sends: auth-required session/new until
# `authenticate`, the machine tool name in `name` beside display text in `title`,
# a string permission id, and a failed turn reported as message text.
_FAKE_AGY = r"""
import json, sys

record = open(sys.argv[1], "a")
authenticated = False
pending = None

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": upd}})

tool = {"toolCallId": "tc-1", "name": "run_command", "title": "echo hi", "kind": "execute",
        "rawInput": {"CommandLine": "echo hi"}}
for line in sys.stdin:
    msg = json.loads(line)
    record.write(line)
    record.flush()
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params", {})
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"promptCapabilities": {"image": True},
                                  "_meta": {"antigravity": {"systemPrompt": {"append": True}}}},
            "authMethods": [{"id": "oauth-personal"}, {"id": "gemini-api-key"}],
        }})
    elif method == "authenticate":
        authenticated = True
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "session/new":
        if not authenticated:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32000, "message": "Authentication required"}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "agy-1"}})
    elif method == "session/prompt":
        text = params["prompt"][0]["text"]
        if "fail" in text:
            update("agy-1", {"sessionUpdate": "agent_message_chunk", "content": {
                "type": "text", "text": "\n⚠ agent executor error: Error 404, Message: no model"}})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            continue
        update("agy-1", {"sessionUpdate": "tool_call", "status": "pending", **tool})
        send({"jsonrpc": "2.0", "id": "1", "method": "session/request_permission", "params": {
            "sessionId": "agy-1", "toolCall": {"sessionUpdate": "tool_call", **tool},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}})
        pending = mid
    elif mid == "1" and method is None:
        update("agy-1", {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1",
                         "status": "completed"})
        update("agy-1", {"sessionUpdate": "agent_message_chunk",
                         "content": {"type": "text", "text": "done"}})
        send({"jsonrpc": "2.0", "id": pending, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 3, "outputTokens": 2}}})
"""


async def _run(executor: AcpExecutor, text: str) -> list[object]:
    return [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": text}], [], "OMNIGENT_SYSTEM_PROMPT"
        )
    ]


@pytest.mark.asyncio
async def test_agy_wire_shapes_drive_auth_prompt_tools_and_errors(tmp_path: Path) -> None:
    agent = tmp_path / "fake_agy.py"
    agent.write_text(_FAKE_AGY)
    record = tmp_path / "requests.jsonl"
    command = shlex.join([sys.executable, str(agent), str(record)])
    executor = AcpExecutor(
        AcpAgentConfig(command=command, name="Antigravity ACP", auth_method_id="gemini-api-key"),
        cwd=str(tmp_path),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
        extension=ANTIGRAVITY_ACP_EXTENSION,
    )

    class _Allow:
        action = "POLICY_ACTION_ALLOW"

    executor._policy_evaluator = AsyncMock(return_value=_Allow())
    executor._elicitation_handler = AsyncMock(return_value=True)
    try:
        first = await _run(executor, "run it")
        second = await _run(executor, "fail please")
    finally:
        await executor.close()

    requests = [json.loads(line) for line in record.read_text().splitlines()]
    by_method = {r.get("method"): r.get("params") for r in requests}
    assert by_method["initialize"]["clientCapabilities"]["fs"] == {
        "readTextFile": True,
        "writeTextFile": False,
    }
    assert by_method["authenticate"] == {"methodId": "gemini-api-key"}
    assert by_method["session/new"]["_meta"] == {
        "antigravity": {"systemPrompt": {"append": "OMNIGENT_SYSTEM_PROMPT"}}
    }
    prompts = [
        r["params"]["prompt"][0]["text"] for r in requests if r.get("method") == "session/prompt"
    ]
    assert prompts == ["run it", "fail please"]

    tool_cards = [e for e in first if isinstance(e, ToolCallRequest)]
    assert [(e.name, e.args) for e in tool_cards] == [("run_command", {"CommandLine": "echo hi"})]
    executor._policy_evaluator.assert_awaited_once_with(
        "PHASE_TOOL_CALL", {"name": "run_command", "arguments": {"CommandLine": "echo hi"}}
    )
    assert isinstance(first[-1], TurnComplete) and first[-1].response == "done"

    assert not [e for e in second if isinstance(e, (TextChunk, TurnComplete))]
    errors = [e for e in second if isinstance(e, ExecutorError)]
    assert [e.message for e in errors] == ["⚠ agent executor error: Error 404, Message: no model"]


def _configure(monkeypatch: pytest.MonkeyPatch, resolved: object) -> AcpAgentConfig:
    def resolve() -> AntigravityCredentials | None:
        if isinstance(resolved, Exception):
            raise resolved
        return resolved  # type: ignore[return-value]

    monkeypatch.setattr(credentials_module, "resolve_antigravity_credentials", resolve)
    return configure_antigravity_acp(AcpAgentConfig(command="/bin/agy acp"))


def test_without_a_gemini_credential_agy_uses_its_google_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _configure(monkeypatch, None)
    assert config.command == "/bin/agy acp"
    assert config.auth_method_id == "oauth-personal"
    assert config.spawn_env == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def test_a_gemini_api_key_reaches_agy_with_its_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _configure(
        monkeypatch,
        AntigravityCredentials("key-1", "https://gateway.example/gemini", model="gemini-3.1-pro"),
    )
    assert config.command == "/bin/agy acp"
    assert config.auth_method_id == "gemini-api-key"
    assert config.model == "gemini-3.1-pro"
    assert config.spawn_env == {
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "GEMINI_API_KEY": "key-1",
        "GOOGLE_GEMINI_BASE_URL": "https://gateway.example/gemini",
    }


def test_a_databricks_profile_runs_agy_behind_the_unity_gateway_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _configure(
        monkeypatch,
        AntigravityCredentials("omnigent-adapter-pending", "https://ws.example", profile="work"),
    )
    assert shlex.split(config.command) == [
        sys.executable,
        "-P",
        "-m",
        "omnigent.harnesses.antigravity_native.gateway",
        "--profile",
        "work",
        "--",
        "/bin/agy",
        "acp",
    ]
    assert config.auth_method_id == "gemini-api-key"
    assert "OMNIGENT_AGY_DATABRICKS_PROFILE" not in config.spawn_env


def test_an_unusable_gemini_provider_points_at_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(OmnigentError) as caught:
        _configure(
            monkeypatch,
            OmnigentError(
                "The selected Gemini provider has no usable API key.", code=ErrorCode.INVALID_INPUT
            ),
        )
    assert caught.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert "omni setup" in caught.value.message
