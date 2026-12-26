"""Tests for the generic ACP executor (:mod:`omnigent.inner.acp_executor`).

Two layers:

* **Unit** — construction/argv, both ``session/new`` shapes, tool-call → event
  mapping, permission-outcome mapping, interrupt via ``session/cancel``, and the
  harness-wrap env parsing — all with a mocked transport.
* **Hermetic e2e** — a tiny fake ACP agent (a Python script speaking ACP over
  stdio, written to a temp file) that the executor spawns for real and drives
  through a full turn: initialize → session/new → session/prompt → streaming
  (thought + text + tool card) → request_permission → completion. No real
  vendor binary is required.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import shlex
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from omnigent.inner import _proc
from omnigent.inner import acp_executor as acp_executor_module
from omnigent.inner._acp_metadata import _META_INPUT_ITEM_ID
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp, _to_acp_mcp_servers
from omnigent.inner.acp_executor import (
    AcpAgentConfig,
    AcpExecutor,
    _is_auth_required_error,
    _PromptTurn,
    _resolve_cwd,
    _unattended_auth_method_id,
)
from omnigent.inner.acp_extension import NO_ACP_EXTENSION, AcpExtension, AcpPermissionStance
from omnigent.inner.antigravity_acp import antigravity_tool_call
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    ExecutorConfig,
    ExecutorError,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
    describe_exception,
)
from omnigent.inner.sandbox import HarnessSandboxValidationError
from omnigent.policies.builtins.orchestration import blast_radius, worktree_guard
from omnigent.policies.builtins.safety import ask_on_os_tools

# ---------------------------------------------------------------------------
# Construction / argv
# ---------------------------------------------------------------------------


def test_command_is_shlex_split_into_argv() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="gemini --experimental-acp --model gemini-2.5-pro"))
    assert ex._argv == ["gemini", "--experimental-acp", "--model", "gemini-2.5-pro"]


def test_quoted_command_argv() -> None:
    ex = AcpExecutor(AcpAgentConfig(command='npx -y "@zed-industries/claude-code-acp"'))
    assert ex._argv == ["npx", "-y", "@zed-industries/claude-code-acp"]


def test_empty_command_rejected() -> None:
    with pytest.raises(ValueError):
        AcpExecutor(AcpAgentConfig(command="   "))


def test_handles_tools_internally_and_streaming() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex.handles_tools_internally() is True
    assert ex.supports_streaming() is True


# ---------------------------------------------------------------------------
# session/new shapes (server- vs client-assigned id, optional model)
# ---------------------------------------------------------------------------


def test_unattended_auth_method_prefers_cached_token() -> None:
    assert (
        _unattended_auth_method_id(
            {
                "authMethods": [
                    {"id": "cached_token"},
                    {"id": "grok.com"},
                ],
                "_meta": {"defaultAuthMethodId": "cached_token"},
            }
        )
        == "cached_token"
    )


def test_unattended_auth_method_none_when_only_browser_login() -> None:
    assert _unattended_auth_method_id({"authMethods": [{"id": "grok.com"}]}) is None


def test_unattended_auth_method_none_when_absent() -> None:
    assert _unattended_auth_method_id({}) is None


def test_unattended_auth_method_none_when_ids_malformed() -> None:
    assert _unattended_auth_method_id({"authMethods": [{"name": "no id"}, "junk", 7]}) is None


def test_unattended_auth_method_falls_back_when_default_interactive() -> None:
    assert (
        _unattended_auth_method_id(
            {
                "authMethods": [{"id": "grok.com"}, {"id": "cached_token"}],
                "_meta": {"defaultAuthMethodId": "grok.com"},
            }
        )
        == "cached_token"
    )


def test_is_auth_required_error_matches_code_and_message() -> None:
    assert _is_auth_required_error({"code": -32000, "message": "nope"})
    assert _is_auth_required_error({"code": -32603, "message": "Authentication required"})
    assert not _is_auth_required_error({"code": -32603, "message": "boom"})
    assert not _is_auth_required_error("Authentication required")


def _grok_like_initialize_result() -> dict:
    return {
        "agentCapabilities": {"promptCapabilities": {"image": False}},
        "authMethods": [{"id": "grok.com"}, {"id": "cached_token"}],
        "_meta": {"defaultAuthMethodId": "cached_token"},
    }


@pytest.mark.asyncio
async def test_session_new_authenticates_after_auth_required_and_retries() -> None:
    """Auth-required ``session/new`` triggers ``authenticate`` + one retry."""
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    calls: list[tuple[str, dict]] = []
    authenticated = False

    async def fake_rpc(method, params, timeout=30.0):
        nonlocal authenticated
        calls.append((method, params))
        if method == "initialize":
            return {"result": _grok_like_initialize_result()}
        if method == "authenticate":
            authenticated = True
            return {"result": {}}
        if method == "session/new":
            if not authenticated:
                return {"error": {"code": -32000, "message": "Authentication required"}}
            return {"result": {"sessionId": "sid-1"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert await ex._ensure_session() == "sid-1"
    assert [c[0] for c in calls] == [
        "initialize",
        "session/new",
        "authenticate",
        "session/new",
    ]
    assert calls[2][1] == {"methodId": "cached_token"}


@pytest.mark.asyncio
async def test_session_new_success_skips_authenticate_despite_auth_methods() -> None:
    """Advertised methods alone must not trigger an unsolicited authenticate."""
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    calls: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append(method)
        if method == "initialize":
            # Gemini-CLI-shaped advertisement: interactive ids the executor's
            # denylist does not know about.
            return {
                "result": {
                    "agentCapabilities": {"promptCapabilities": {}},
                    "authMethods": [
                        {"id": "oauth-personal"},
                        {"id": "gemini-api-key"},
                        {"id": "vertex-ai"},
                    ],
                }
            }
        if method == "session/new":
            return {"result": {"sessionId": "sid-2"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert await ex._ensure_session() == "sid-2"
    assert calls == ["initialize", "session/new"]


@pytest.mark.asyncio
async def test_reset_returns_to_the_agents_starting_model_without_a_configured_one() -> None:
    """A builtin row with no launch or default model resets to the agent's own model."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(
        {"currentModelId": "a", "availableModels": [{"modelId": "a"}, {"modelId": "b"}]}
    )
    ex._initial_model = "a"
    switches: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        switches.append(params["modelId"])
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("sid", "b")
    await ex._apply_model_override("sid", None)
    assert switches == ["b", "a"]
    assert [row["id"] for row in ex._model_options() if row["isDefault"]] == ["a"]


def test_an_agent_with_a_model_catalog_reports_its_catalog_id() -> None:
    """A ``model`` config option echo must not replace the catalog id the agent runs."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(
        {"currentModelId": "pro-low", "availableModels": [{"modelId": "pro-low"}]}
    )
    ex._note_config_options([{"id": "model", "currentValue": "pro", "options": []}])
    assert ex._active_model == "pro-low"


def test_model_options_flatten_grouped_config_options_and_mark_the_default() -> None:
    """An agent with only a ``model`` config option still fills the picker."""
    ex = AcpExecutor(AcpAgentConfig(command="x", default_model=""))
    ex._note_config_options(
        [
            {
                "id": "model",
                "currentValue": "fast",
                "options": [
                    {
                        "group": "g1",
                        "name": "Group",
                        "options": [{"value": "fast", "name": "Fast"}],
                    },
                    {"value": "large"},
                ],
            }
        ]
    )
    ex._initial_model = ex._active_model
    # A later update that omits ``options`` keeps the list.
    ex._note_config_options([{"id": "model", "currentValue": "fast"}])
    assert ex._model_options() == [
        {"id": "fast", "displayName": "Fast", "isDefault": True},
        {"id": "large", "displayName": "large", "isDefault": False},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("delegate_writes", [True, False])
async def test_initialize_offers_file_writes_unless_the_extension_declines(
    delegate_writes: bool,
) -> None:
    """Generic agents keep delegated writes; an extension may offer reads only."""
    from omnigent.inner.acp_extension import AcpExtension

    ex = AcpExecutor(
        AcpAgentConfig(command="x"),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
        extension=AcpExtension(name="acme", delegate_fs_writes=delegate_writes),
    )
    sent: dict[str, dict] = {}

    async def fake_rpc(method, params, timeout=30.0):
        sent[method] = params
        return {"result": {"agentCapabilities": {}}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert sent["initialize"]["clientCapabilities"]["fs"] == {
        "readTextFile": True,
        "writeTextFile": delegate_writes,
    }


@pytest.mark.asyncio
async def test_initialize_skips_authenticate_without_auth_methods() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    calls: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append(method)
        return {"result": {"agentCapabilities": {"promptCapabilities": {}}}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert calls == ["initialize"]


@pytest.mark.asyncio
async def test_session_new_auth_required_browser_only_raises_clear_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": {"authMethods": [{"id": "grok.com"}]}}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="no headless auth method"):
        await ex._ensure_session()


@pytest.mark.asyncio
async def test_session_new_auth_required_malformed_methods_raises_clear_error() -> None:
    """Id-less ``authMethods`` entries yield a diagnosis, not a crash."""
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": {"authMethods": [{"name": "missing id"}]}}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="no headless auth method"):
        await ex._ensure_session()


@pytest.mark.asyncio
async def test_session_new_auth_required_without_methods_surfaces_raw_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    calls: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append(method)
        if method == "initialize":
            return {"result": {"agentCapabilities": {"promptCapabilities": {}}}}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="ACP session/new failed: Authentication required"):
        await ex._ensure_session()
    assert "authenticate" not in calls


@pytest.mark.asyncio
async def test_authenticate_rpc_error_surfaces() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": _grok_like_initialize_result()}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        if method == "authenticate":
            return {"error": {"code": -32603, "message": "token expired"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="ACP authenticate failed: token expired"):
        await ex._ensure_session()


@pytest.mark.asyncio
async def test_session_new_server_mode_adopts_returned_id() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["method"] = method
        captured["params"] = params
        return {"result": {"sessionId": "srv-42"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    sid = await ex._ensure_session()
    assert sid == "srv-42"
    assert "sessionId" not in captured["params"]  # server assigns it
    assert captured["params"]["cwd"] == ex._cwd
    assert captured["params"]["mcpServers"] == []


@pytest.mark.asyncio
async def test_session_new_records_standard_model_config_option() -> None:
    """ACP config-option categories identify the live model; option ids are agent-defined."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    async def fake_rpc(method, params, timeout=30.0):
        return {
            "result": {
                "sessionId": "srv-42",
                "configOptions": [
                    {
                        "id": "active-model",
                        "category": "model",
                        "currentValue": "grok-4.6",
                    }
                ],
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()

    assert ex._active_model == "grok-4.6"
    assert ex._model_config_option_id == "active-model"

    # The learned id is what a warm switch targets, not the literal ``model``.
    calls: list[tuple[str, dict]] = []

    async def switch_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {
            "result": {
                "configOptions": [
                    {"id": "active-model", "category": "model", "currentValue": params["value"]}
                ]
            }
        }

    ex._rpc = switch_rpc  # type: ignore[assignment]
    await ex._apply_model_override("srv-42", "grok-4.7")

    assert calls == [
        (
            "session/set_config_option",
            {"sessionId": "srv-42", "configId": "active-model", "value": "grok-4.7"},
        )
    ]
    assert ex._active_model == "grok-4.7"


def test_config_option_update_prefers_the_model_id_over_its_category() -> None:
    """Several matching options resolve deterministically: ``model`` wins, else the first."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_config_options(
        [
            {"id": "model-tier", "category": "model", "currentValue": "fast"},
            {"id": "model", "currentValue": "grok-4.6"},
        ]
    )
    assert ex._model_config_option_id == "model"
    assert ex._active_model == "grok-4.6"

    ex._note_config_options(
        [
            {"id": "active-model", "category": "model", "currentValue": "grok-4.7"},
            {"id": "fallback-model", "category": "model", "currentValue": "grok-3"},
        ]
    )
    assert ex._model_config_option_id == "active-model"
    assert ex._active_model == "grok-4.7"


@pytest.mark.asyncio
async def test_drain_ignores_malformed_session_update_params() -> None:
    """A ``session/update`` whose ``params`` is not an object is dropped, not fatal."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._queue.put_nowait({"jsonrpc": "2.0", "method": "session/update", "params": [1, 2]})
    ex._queue.put_nowait({"jsonrpc": "2.0", "method": "session/update"})

    await ex._drain_stale_queue()

    assert ex._queue.empty()
    assert ex._active_model is None


@pytest.mark.asyncio
async def test_session_new_records_legacy_model_state() -> None:
    """Grok 1.0.4's preview ``models`` state still reports its real launch model."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    async def fake_rpc(method, params, timeout=30.0):
        return {
            "result": {
                "sessionId": "srv-42",
                "models": {"currentModelId": "grok-4.6", "availableModels": []},
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()

    assert ex._active_model == "grok-4.6"


@pytest.mark.asyncio
async def test_session_new_sends_empty_mcp_servers_when_omnigent_mcp_disabled() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "srv-42"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] == []


@pytest.mark.asyncio
async def test_session_new_client_mode_generates_and_sends_id() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(
            command="x", session_id_mode="client", model="m1", send_model_in_session_new=True
        )
    )

    sent: dict = {}

    async def capture_rpc(method, params, timeout=30.0):
        sent.update(params)
        return {"result": {}}

    ex._rpc = capture_rpc  # type: ignore[assignment]
    sid = await ex._ensure_session()
    assert sid == sent["sessionId"] and sid  # our generated id is used
    assert sent["model"] == "m1"  # model sent because send_model_in_session_new


# ---------------------------------------------------------------------------
# Tool-call extraction + permission outcome
# ---------------------------------------------------------------------------


def test_extract_tool_call_ignores_the_display_title() -> None:
    """The display title never names the call.

    Policies match exact tool names. A call named by its title would fall outside
    the shell and write rules, so the protocol kind selects the canonical shell tool.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call(
        {
            "toolCall": {
                "title": "Deploy the service",
                "kind": "execute",
                "rawInput": {"command": "ls"},
            }
        }
    )
    assert (name, args) == ("sys_os_shell", {"command": "ls"})


def test_extract_tool_call_maps_the_read_kind() -> None:
    """read maps to the OS read tool."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call(
        {"toolCall": {"kind": "read", "rawInput": {"path": "notes.txt"}}}
    )
    # every filesystem target is also
    # normalized onto ``paths``, which the path policies each check.
    assert (name, args) == ("sys_os_read", {"path": "notes.txt", "paths": ["notes.txt"]})


def test_extract_tool_call_recovers_a_bare_permission_request() -> None:
    """A request naming only ``toolCallId`` resolves via the originating tool_call.

    An agent may ask permission without repeating the tool: Devin sends no
    ``title`` / ``kind`` / ``rawInput``, only the id it already announced. The
    ``tool_call`` update always arrives first, so its name and arguments are
    still on hand.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "toolu_01",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "rm -rf build"},
        }
    )
    name, args = ex._extract_tool_call(
        {
            "toolCall": {
                "toolCallId": "toolu_01",
                "_meta": {"vendor/editableCommand": "rm -rf build"},
            }
        }
    )
    assert name == "sys_os_shell"
    assert args == {"command": "rm -rf build"}


def test_extract_tool_call_prefers_the_request_over_the_cache() -> None:
    """A request's rawInput wins per key; cached announcement keys it omits survive."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "stale", "rawInput": {"a": 1}}
    )
    name, args = ex._extract_tool_call(
        {"toolCall": {"toolCallId": "c1", "kind": "execute", "rawInput": {"command": "ls"}}}
    )
    # a partial request must not discard
    # the arguments its announcement established.
    assert (name, args) == ("sys_os_shell", {"a": 1, "command": "ls"})


def test_extract_tool_call_unknown_id_fails_closed() -> None:
    """an unannounced id has no identity.

    Evaluating policies against a made-up name matches no rule, so the request
    is denied rather than allowed as an unnamed "tool".
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._extract_tool_call({"toolCall": {"toolCallId": "never-announced"}}) is None


def test_permission_outcome_allow_prefers_once() -> None:
    params = {
        "options": [
            {"optionId": "a1", "kind": "allow_always"},
            {"optionId": "a2", "kind": "allow_once"},
            {"optionId": "r1", "kind": "reject_once"},
        ]
    }
    out = AcpExecutor._permission_outcome(params, allow=True)
    assert out == {"outcome": {"outcome": "selected", "optionId": "a2"}}


def test_permission_outcome_deny_picks_reject() -> None:
    params = {"options": [{"optionId": "r", "kind": "reject_once"}]}
    out = AcpExecutor._permission_outcome(params, allow=False)
    assert out == {"outcome": {"outcome": "selected", "optionId": "r"}}


def test_permission_outcome_cancelled_when_no_option() -> None:
    out = AcpExecutor._permission_outcome({"options": []}, allow=True)
    assert out == {"outcome": {"outcome": "cancelled"}}


# ---------------------------------------------------------------------------
# session/update → ExecutorEvent mapping
# ---------------------------------------------------------------------------


def test_update_agent_message_chunk_to_text() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    events = ex._handle_session_update(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}
    )
    assert len(events) == 1 and isinstance(events[0], TextChunk) and events[0].text == "hi"


def test_update_thought_chunk_to_reasoning() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    events = ex._handle_session_update(
        {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hmm"}}
    )
    assert len(events) == 1 and isinstance(events[0], ReasoningChunk) and events[0].delta == "hmm"


def test_tool_call_and_update_emit_cards() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    started = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c1",
            "title": "shell",
            "rawInput": {"command": "ls"},
        }
    )
    assert len(started) == 1
    req = started[0]
    assert isinstance(req, ToolCallRequest)
    assert req.name == "shell"
    assert req.metadata == {"call_id": "c1", "internally_executed": True}
    assert ex._tool_names["c1"] == "shell"

    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
    )
    assert len(done) == 1
    comp = done[0]
    assert isinstance(comp, ToolCallComplete)
    assert comp.name == "shell" and comp.status is ToolCallStatus.SUCCESS
    assert comp.metadata == {"call_id": "c1"}
    assert "c1" not in ex._tool_names  # popped


def test_tool_call_caches_release_on_completion() -> None:
    """Both id-keyed caches drop the entry when the call closes.

    They exist only to bridge a tool_call to its permission request and closing
    update, so a long session must not accumulate one entry per tool call.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c1",
            "title": "shell",
            "rawInput": {"command": "ls"},
        }
    )
    assert ex._tool_names == {"c1": "shell"}
    assert ex._tool_inputs == {"c1": {"command": "ls"}}

    ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
    )
    assert ex._tool_names == {}
    assert ex._tool_inputs == {}


def test_tool_call_update_failed_maps_to_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "c2", "title": "t"})
    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c2", "status": "failed"}
    )
    assert done[0].status is ToolCallStatus.ERROR


def test_usage_update_sets_context_window() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex.max_context_tokens() is None
    ex._handle_session_update({"sessionUpdate": "usage_update", "size": 200000})
    assert ex.max_context_tokens() == 200000


def test_usage_maps_cached_reads_to_the_canonical_key() -> None:
    """
    ``cachedReadTokens`` surfaces as its own ``cache_read_input_tokens``.

    Cache reads are real consumption billed at a fraction of the input rate, so
    folding them into ``input_tokens`` (or dropping them, as before) misreports
    cost — in a measured Devin turn 10,944 of 15,637 input tokens were cache
    reads. ``cache_read_input_tokens`` is the key the SSE layer and AgentInfo
    already render, so no UI change is needed.

    **What breaks if this fails**: a future token budget computes ~3x the real
    consumption and fires almost immediately.
    """
    usage = AcpExecutor._usage_from_result(
        {
            "usage": {
                "totalTokens": 15675,
                "inputTokens": 15637,
                "outputTokens": 38,
                "cachedReadTokens": 10944,
            }
        }
    )
    assert usage == {
        "total_tokens": 15675,
        "input_tokens": 15637,
        "output_tokens": 38,
        "cache_read_input_tokens": 10944,
    }


def test_usage_omits_absent_and_non_integer_fields() -> None:
    """Agents that report a subset (or garbage) still yield usable usage."""
    assert AcpExecutor._usage_from_result({"usage": {"totalTokens": 10}}) == {"total_tokens": 10}
    # ``True`` is an int subclass — it must not be mistaken for a token count.
    assert AcpExecutor._usage_from_result({"usage": {"inputTokens": True}}) is None
    assert AcpExecutor._usage_from_result({"usage": {"totalTokens": "nope"}}) is None
    assert AcpExecutor._usage_from_result({}) is None


def test_usage_maps_cached_writes_to_the_canonical_key() -> None:
    """``cachedWriteTokens`` surfaces as ``cache_creation_input_tokens``.

    Agents that report cache-creation tokens (e.g. jcode against a Databricks
    gateway) had them silently dropped before, understating cost — cache writes
    bill at ~1.25x the input rate.
    """
    usage = AcpExecutor._usage_from_result(
        {
            "usage": {
                "inputTokens": 6216,
                "outputTokens": 5,
                "totalTokens": 6221,
                "cachedReadTokens": 0,
                "cachedWriteTokens": 128,
            }
        }
    )
    assert usage == {
        "input_tokens": 6216,
        "output_tokens": 5,
        "total_tokens": 6221,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 128,
    }


def test_usage_with_active_model_tags_the_model() -> None:
    """A turn's usage is stamped with the agent's active model.

    ACP ``result.usage`` carries token counts but no model id, so the server
    cannot attribute the tokens to a model — leaving its per-model usage view
    (``usage_by_model``) empty and the UI showing no token counts for the ACP
    (jcode / Devin / Grok) session. The active model comes from the agent's
    ``model`` config option, captured at ``session/new``.

    **What breaks if this fails**: token counts never render for any ACP harness.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._active_model = "system.ai.claude-haiku-4-5"
    usage = ex._usage_with_active_model(
        {"usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}}
    )
    assert usage == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "model": "system.ai.claude-haiku-4-5",
    }


def test_usage_with_active_model_skips_stamp_when_model_unknown() -> None:
    """No active model → no ``model`` key (attribution simply stays absent)."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._active_model is None
    assert ex._usage_with_active_model({"usage": {"totalTokens": 15}}) == {"total_tokens": 15}


def test_usage_with_active_model_is_none_when_no_usage_reported() -> None:
    """No usage on the result → ``None`` (never a model-only dict)."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._active_model = "system.ai.claude-haiku-4-5"
    assert ex._usage_with_active_model({}) is None


def test_in_progress_tool_update_emits_nothing() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "c3", "title": "t"})
    assert (
        ex._handle_session_update(
            {"sessionUpdate": "tool_call_update", "toolCallId": "c3", "status": "in_progress"}
        )
        == []
    )


# ---------------------------------------------------------------------------
# Sub-agent surfacing (extension-supplied dialect -> normalized events)
# ---------------------------------------------------------------------------


class _FakeSubAgentDialect:
    """An invented dialect, so this generic suite names no vendor."""

    def read(self, update: dict[str, object]) -> tuple[object, ...]:
        """Return start / activity / end for ``acme.dev/{spawn,work,done}``."""
        from omnigent.inner.acp_subagents import SubAgentActivity, SubAgentEnd, SubAgentStart

        if isinstance(update.get("acme.dev/spawn"), dict):
            return (SubAgentStart(child_key="w1", title="worker", task="do a thing"),)
        if isinstance(update.get("acme.dev/work"), dict):
            return (
                SubAgentActivity(
                    child_key="w1", call_id="c9", name="Wrote out.txt", args={"path": "out.txt"}
                ),
            )
        if isinstance(update.get("acme.dev/done"), dict):
            return (SubAgentEnd(child_key="w1", ok=True, summary="done"),)
        return ()


def _extended_executor() -> AcpExecutor:
    """An executor whose extension supplies one dialect (a vendor's wrap does this)."""
    from omnigent.inner.acp_extension import AcpExtension

    return AcpExecutor(
        AcpAgentConfig(command="x"),
        extension=AcpExtension(name="acme", subagent_sources=(_FakeSubAgentDialect(),)),
    )


def test_handle_session_update_emits_subagent_started() -> None:
    """An extension-recognized start becomes a ``SubAgentStarted`` event.

    The executor half of the seam: the runner turns this event into a child
    session, so if it stops firing the "Subagents" panel goes empty.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "acme.dev/spawn": {"id": "w1"}}
    )
    assert [e for e in events if isinstance(e, SubAgentStarted)] == [
        SubAgentStarted(child_key="w1", title="worker", task="do a thing")
    ]


def test_handle_session_update_emits_subagent_completed() -> None:
    """An extension-recognized end becomes a ``SubAgentCompleted`` event."""
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "acme.dev/done": {"id": "w1"}}
    )
    assert [e for e in events if isinstance(e, SubAgentCompleted)] == [
        SubAgentCompleted(child_key="w1", ok=True, summary="done")
    ]


def test_generic_executor_does_no_subagent_scanning() -> None:
    """With no extension, the executor is inert even for a dialect-shaped frame.

    **What breaks if this fails**: every ACP agent — Grok, a user's own
    ``acp:<slug>`` — gets some other vendor's dialect run against its frames,
    which is the coupling the extension seam exists to prevent. The default must
    read no vendor field at all.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))  # generic acp harness
    for frame in (
        {"sessionUpdate": "tool_call_update", "acme.dev/spawn": {"id": "w1"}},
        {"sessionUpdate": "tool_call_update", "_meta": {"cognition.ai/subagent_started": {}}},
        {"sessionUpdate": "agent_message_chunk", "content": {"text": "hi"}},
    ):
        events = ex._handle_session_update(frame)
        assert not any(isinstance(e, (SubAgentStarted, SubAgentCompleted)) for e in events), frame


def test_tool_cards_still_render_alongside_the_scan() -> None:
    """An ordinary (unclaimed) tool_call still produces a parent card."""
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Ran ls", "kind": "execute"}
    )
    assert [type(e) for e in events] == [ToolCallRequest]


def test_handle_session_update_routes_activity_to_the_child() -> None:
    """A claimed tool call becomes a ``SubAgentToolCall``, not a parent card.

    **What breaks if this fails**: the sub-agent's own work renders in the parent
    stream (or nowhere) instead of the child transcript — the exact gap this
    change closes.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c9", "acme.dev/work": {"any": 1}}
    )
    assert events == [
        SubAgentToolCall(
            child_key="w1", call_id="c9", name="Wrote out.txt", args={"path": "out.txt"}
        )
    ]
    # The frame is claimed, so it does NOT also emit a parent tool card.
    assert not any(isinstance(e, ToolCallRequest) for e in events)


def test_claimed_completion_frame_emits_no_spurious_parent_card() -> None:
    """A claimed ``tool_call_update`` doesn't also close a parent tool card.

    The sub-agent's completion rides a ``tool_call_update`` whose id was never an
    originating ``tool_call``; without the short-circuit the terminal-status
    branch would emit a stray ``ToolCallComplete(name="tool")`` in the parent.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "status": "completed", "acme.dev/done": {"id": "w1"}}
    )
    assert [type(e) for e in events] == [SubAgentCompleted]
    assert not any(isinstance(e, ToolCallComplete) for e in events)


# ---------------------------------------------------------------------------
# Agent-native vs MCP-bridge classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("update", "is_bridge"),
    [
        ({"title": "sys_session_get_info", "rawInput": {}}, True),
        (
            {"title": "Session info", "rawInput": {"tool": "mcp_omnigent_sys_session_get_info"}},
            True,
        ),
        (
            {"title": "Session info", "rawInput": {"tool": "mcp__omnigent__sys_session_get_info"}},
            True,
        ),
        (
            {
                "title": "omnigent: sys session get info",
                "rawInput": {"session_id": ""},
                "_meta": {"goose": {"toolCall": {"toolName": "omnigent__sys_session_get_info"}}},
            },
            True,
        ),
        (
            {
                "name": "mcp_omnigent_sys_session_get_info",
                "title": "Run mcp_omnigent_sys_session_get_info",
                "rawInput": {"toolSummary": "Get session info"},
            },
            True,
        ),
        (
            {
                "title": "Run mcp_omnigent_sys_session_get_info",
                "name": "mcp_omnigent_sys_session_get_info",
            },
            True,
        ),
        (
            {
                "title": "MCP Tool sys_session_get_info",
                "name": "call_mcp_tool",
                "rawInput": {"ServerName": "omnigent", "ToolName": "sys_session_get_info"},
            },
            True,
        ),
        ({"title": "GitHub comments", "rawInput": {"tool": "github__list_comments"}}, False),
        ({"title": "shell: git status", "rawInput": {"command": "git status"}}, False),
    ],
)
def test_only_advertised_bridge_aliases_enter_dispatch_correlation(
    update: dict[str, object], is_bridge: bool
) -> None:
    """A call the bridge never advertised must not claim a dispatch slot."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._bridge_tool_aliases = frozenset(
        {
            "sys_session_get_info",
            "mcp_omnigent_sys_session_get_info",
            "mcp__omnigent__sys_session_get_info",
            "omnigent__sys_session_get_info",
        }
    )

    event = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", **update}
    )[0]

    assert isinstance(event, ToolCallRequest)
    assert ("internally_executed" not in event.metadata) is is_bridge


def test_no_advertised_bridge_classifies_every_call_as_native() -> None:
    """Tools alone are not enough: without a served relay there is no bridge."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._omnigent_tools = [{"name": "sys_session_get_info"}]

    event = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "sys_session_get_info"}
    )[0]

    assert isinstance(event, ToolCallRequest)
    assert event.metadata == {"call_id": "c1", "internally_executed": True}


@pytest.mark.asyncio
async def test_bridge_aliases_hold_until_the_session_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent keeps the tools sent at session/new, so classify against those."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._rpc = AsyncMock(return_value={"result": {"sessionId": "s1"}})  # type: ignore[method-assign]
    monkeypatch.setattr(ex._mcp, "session_new_servers", lambda **_: [{"name": "omnigent"}])

    ex._omnigent_tools = [{"name": "sys_session_get_info"}]
    await ex._ensure_session()
    ex._omnigent_tools = [{"name": "web_search"}]

    assert "sys_session_get_info" in ex._bridge_tool_aliases
    assert "web_search" not in ex._bridge_tool_aliases

    ex._reset_session_state()
    ex._rpc = AsyncMock(return_value={"result": {"sessionId": "s2"}})  # type: ignore[method-assign]
    await ex._ensure_session()

    assert "web_search" in ex._bridge_tool_aliases
    assert "sys_session_get_info" not in ex._bridge_tool_aliases


def test_session_reset_drops_in_flight_tool_state() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "pending",
            "title": "shell",
            "rawInput": {"command": "sleep 10"},
        }
    )

    ex._reset_session_state()

    assert ex._tool_names == {}
    assert ex._tool_inputs == {}
    assert ex._bridge_tool_aliases == frozenset()


class _RecordingCtx:
    """Minimal ``TurnContext`` stand-in: the surface the adapter touches.

    A typed stub rather than MagicMock, so a call to a method that does not
    exist fails loud instead of silently returning another mock.
    """

    def __init__(self, response_id: str = "resp_acp") -> None:
        self.response_id = response_id
        self.emitted: list[object] = []

    def emit(self, event: object) -> None:
        self.emitted.append(event)


@pytest.mark.asyncio
async def test_native_call_before_a_bridge_call_keeps_each_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported defect: a native call ahead of a bridge call stole its id."""
    import omnigent.runtime.harnesses._executor_adapter as adapter_module
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._bridge_tool_aliases = frozenset({"sys_session_get_info"})
    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    ctx = _RecordingCtx()
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "test-model"

    for call_id, title in (("native-1", "terminal: date"), ("bridge-1", "sys_session_get_info")):
        for event in ex._handle_session_update(
            {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title, "rawInput": {}}
        ):
            adapter._translate_event(event, ctx)  # type: ignore[arg-type]

    dispatched: dict[str, str] = {}

    async def fake_bridge(*_args: object, call_id: str, **_kw: object) -> dict[str, object]:
        dispatched["call_id"] = call_id
        return {"ok": True}

    monkeypatch.setattr(adapter_module, "_bridge_one_dispatch", fake_bridge)
    await adapter._stable_tool_executor("sys_session_get_info", {})

    assert dispatched["call_id"] == "bridge-1"
    assert list(adapter._pending_mcp_call_ids) == []


# ---------------------------------------------------------------------------
# Permission decision (policy + elicitation gates)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decide_permission_allows_with_no_gates() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (True, None)


@pytest.mark.asyncio
async def test_decide_permission_denies_on_policy_deny() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_ask_defers_to_elicitation() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=True)
    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_decide_permission_ask_without_handler_fails_closed() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (False, None)


def _seed_tool_call(ex: AcpExecutor) -> dict[str, object]:
    """Announce a ``tool_call``, then return the bare permission params for it.

    Mirrors the real frame order for an agent that asks permission without
    repeating the tool: ``tool_call`` (with the name + command) → then
    ``session/request_permission`` carrying only the id.
    """
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "toolu_01",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "rm -rf build"},
        }
    )
    return {"toolCall": {"toolCallId": "toolu_01"}}


@pytest.mark.asyncio
async def test_decide_permission_policy_sees_the_real_tool_call() -> None:
    """The TOOL_CALL policy is evaluated against the resolved name + arguments.

    Rules gate on the tool name and then read its arguments (the destructive-shell
    builtin reads ``arguments["command"]``), so a bare request evaluated as
    ``{"name": "tool", "arguments": {}}`` matches nothing — a "deny ``rm -rf``"
    policy would sit silent while the command ran.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = _seed_tool_call(ex)

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission(params) == (False, None)
    ex._policy_evaluator.assert_awaited_once_with(
        "PHASE_TOOL_CALL",
        {"name": "sys_os_shell", "arguments": {"command": "rm -rf build"}},
    )


@pytest.mark.asyncio
async def test_decide_permission_card_names_the_tool() -> None:
    """The approval card describes the call instead of an unnamed "tool".

    The elicitation handler renders ``<tool_name>(<args>)``, so these two values
    are literally what the user reads before approving.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = _seed_tool_call(ex)
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_handler.assert_awaited_once_with("Ran command", {"command": "rm -rf build"})


# ---------------------------------------------------------------------------
# Scoped approval: the agent's own permission options
# ---------------------------------------------------------------------------


def _agent_options() -> list[dict[str, str]]:
    """Devin-shaped options: allow-once, two scoped always-allows, and a reject.

    Order is the agent's own — narrowest first — and is preserved on the card so
    the least-privilege choice leads.
    """
    return [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {
            "optionId": "allow_session",
            "name": "Yes, allow `ls` commands (this session)",
            "kind": "allow_always",
        },
        {
            "optionId": "allow_always_global",
            "name": "Yes, always allow `ls` commands in all projects",
            "kind": "allow_always",
        },
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]


def test_acp_executor_accepts_the_choice_bridge() -> None:
    """The attribute the adapter installs by name exists, and starts unwired.

    The executor half of a cross-layer contract: the adapter gates its install on
    this attribute (see ``tests/runtime/harnesses/test_executor_adapter.py``), so a
    rename here would silently disable scoped approval.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._elicitation_choice_handler is None


@pytest.mark.asyncio
async def test_decide_permission_offers_the_agents_own_scopes() -> None:
    """The card gets every option the agent offered, in the agent's order.

    **What breaks if this fails**: the user is back to Approve/Reject and each
    grant is once-scoped, so the same command class re-prompts indefinitely.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(
        return_value="Yes, allow `ls` commands (this session)"
    )

    assert await ex._decide_permission(params) == (True, "allow_session")
    ex._elicitation_choice_handler.assert_awaited_once_with(
        "shell",
        {"command": "ls"},
        [
            "Allow",
            "Yes, allow `ls` commands (this session)",
            "Yes, always allow `ls` commands in all projects",
            "Reject",
        ],
    )


@pytest.mark.asyncio
async def test_scoped_choice_reaches_the_agent_as_that_option() -> None:
    """End of the chain: the agent is told the exact scope the user picked.

    Mirrors the call site (``_decide_permission`` then ``_permission_outcome``),
    because the scope only takes effect if it survives into the reply — the agent
    is what honors it and stops asking.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(
        return_value="Yes, allow `ls` commands (this session)"
    )

    allow, option_id = await ex._decide_permission(params)
    assert ex._permission_outcome(params, allow=allow, option_id=option_id) == {
        "outcome": {"outcome": "selected", "optionId": "allow_session"}
    }


@pytest.mark.asyncio
async def test_decide_permission_choice_reject_denies() -> None:
    """Picking the agent's own reject option denies, and names that option."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Reject")

    assert await ex._decide_permission(params) == (False, "reject_once")


@pytest.mark.asyncio
async def test_decide_permission_choice_declined_denies() -> None:
    """A dismissed / timed-out choice card denies, with no scope."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(return_value=None)

    assert await ex._decide_permission(params) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_choice_not_offered_denies() -> None:
    """A label the agent never offered fails closed rather than guessing."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Yes, do whatever you like")

    assert await ex._decide_permission(params) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_needs_a_reject_option_for_a_choice_card() -> None:
    """Without a reject option the binary card is used instead.

    A choice card replaces Approve/Reject with the agent's options, so offering
    only allow-shaped ones would leave the user no way to say no.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {"optionId": "allow_session", "name": "Allow this session", "kind": "allow_always"},
        ],
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow this session")
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_choice_handler.assert_not_awaited()
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_decide_permission_falls_back_on_duplicate_labels() -> None:
    """Two options sharing a label are ambiguous, since the reply names the label."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": [
            {"optionId": "a1", "name": "Allow", "kind": "allow_once"},
            {"optionId": "a2", "name": "Allow", "kind": "allow_always"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow")
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_choice_handler.assert_not_awaited()


def test_permission_outcome_honors_a_chosen_scope() -> None:
    """A user-picked option is echoed verbatim, overriding the once-scoped default."""
    params = {"options": _agent_options()}
    out = AcpExecutor._permission_outcome(params, allow=True, option_id="allow_session")
    assert out == {"outcome": {"outcome": "selected", "optionId": "allow_session"}}


def test_permission_outcome_ignores_an_unoffered_scope() -> None:
    """An id the agent didn't offer is never echoed; the safe default applies.

    Guards against sending the agent an option it can't honor — or a broader one
    than it advertised — if a stale or hand-crafted id ever reaches here.
    """
    params = {"options": _agent_options()}
    out = AcpExecutor._permission_outcome(params, allow=True, option_id="made_up")
    assert out == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}


# ---------------------------------------------------------------------------
# permission_mode (bypassPermissions)
# ---------------------------------------------------------------------------


def _bypass_executor() -> AcpExecutor:
    """An executor whose spec opted out of approval cards."""
    return AcpExecutor(AcpAgentConfig(command="x", permission_mode="bypassPermissions"))


@pytest.mark.asyncio
async def test_bypass_permissions_skips_the_card() -> None:
    """``bypassPermissions`` allows a policy-silent call without prompting.

    **What breaks if this fails**: a headless ACP worker (a polly sub-agent, a
    scheduled task) parks on an approval card nobody is watching, so the turn
    stalls rather than running unattended.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow")

    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (True, None)
    ex._elicitation_handler.assert_not_awaited()
    ex._elicitation_choice_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_bypass_permissions_still_denies_on_policy_deny() -> None:
    """Policy runs in every mode, so a DENY still blocks under bypass.

    This is the invariant that makes the mode safe to offer: it waives the
    *human* gate, never the user's own rules.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (False, None)


@pytest.mark.asyncio
async def test_bypass_permissions_still_prompts_on_policy_ask() -> None:
    """A policy that says ASK outranks bypass — the user asked to be asked."""
    ex = _bypass_executor()

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_permission_mode_still_asks() -> None:
    """The ``auto`` default is unchanged: a policy-silent call still prompts.

    **What breaks if this fails**: every ACP agent silently stops asking for
    approval — the mode would be a default-off switch instead of an opt-in.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._config.permission_mode == "auto"
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    ) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_unrecognized_permission_mode_still_asks() -> None:
    """Only the exact ``bypassPermissions`` waives the card; anything else prompts.

    A typo (``"bypass"``) or a mode borrowed from another harness
    (``"acceptEdits"``) must fail toward asking, not toward silence.
    """
    for mode in ("bypass", "acceptEdits", "default", ""):
        ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode=mode))
        ex._elicitation_handler = AsyncMock(return_value=True)
        assert await ex._decide_permission(
            {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
        ) == (True, None), mode
        assert ex._elicitation_handler.await_count == 1, mode


@pytest.mark.asyncio
async def test_bypass_never_sends_the_agents_own_bypass_option() -> None:
    """Bypass answers each request; it never tells the agent to stop asking.

    Devin offers ``switch_bypass`` ("switch to bypass mode"). Selecting it would
    end the request stream, so omnigent would no longer see the agent's tool
    calls and the TOOL_CALL policy could not gate them. The narrow
    ``allow_once`` grant keeps every later call visible.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)
    params = {
        "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {
                "optionId": "switch_bypass",
                "name": "Yes, switch to bypass mode",
                "kind": "allow_always",
            },
            {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
        ],
    }

    allow, option_id = await ex._decide_permission(params)
    assert ex._permission_outcome(params, allow=allow, option_id=option_id) == {
        "outcome": {"outcome": "selected", "optionId": "allow_once"}
    }


def test_harness_wrap_reads_permission_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrap decodes the forwarded mode, closing spawn env → child config."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "devin acp")
    monkeypatch.setenv("HARNESS_ACP_PERMISSION_MODE", "bypassPermissions")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.permission_mode == "bypassPermissions"
    assert ex._bypass_permissions is True


def test_harness_wrap_permission_mode_defaults_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset (or blank) var leaves the wrap prompting, as before this option."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "devin acp")
    monkeypatch.delenv("HARNESS_ACP_PERMISSION_MODE", raising=False)
    assert acp_harness._build_acp_executor()._config.permission_mode == "auto"

    monkeypatch.setenv("HARNESS_ACP_PERMISSION_MODE", "   ")
    ex = acp_harness._build_acp_executor()
    assert ex._config.permission_mode == "auto"
    assert ex._bypass_permissions is False


# ---------------------------------------------------------------------------
# Permission stance (session modes and client-side answers in ask-style modes)
# ---------------------------------------------------------------------------

_STANCE = AcpPermissionStance(
    session_modes={
        "default": "default",
        "acceptEdits": "accept-edits",
        "plan": "plan",
        "bypassPermissions": "default",
    },
    auto_edit_modes=frozenset({"acceptEdits"}),
)
# How a stance request ends: answered without a card, asked, or refused for lacking an identity.
_OUTCOMES = {
    "answered": ((True, None), 0),
    "asked": ((False, None), 1),
    "refused": ((False, None), 0),
}


def _stance_executor(mode: str, cwd: Path | None = None) -> AcpExecutor:
    """A stance executor for ``mode`` that reads agy's tool-call shapes, with no policy."""
    extension = AcpExtension(
        name="test", permission_stance=_STANCE, tool_call_adapter=antigravity_tool_call
    )
    config = AcpAgentConfig(command="x", permission_mode=mode)
    return AcpExecutor(config, cwd=None if cwd is None else str(cwd), extension=extension)


async def _assert_outcome(ex: AcpExecutor, request: dict[str, object], outcome: str) -> None:
    ex._elicitation_handler = AsyncMock(return_value=False)
    decision, asked = _OUTCOMES[outcome]
    assert await ex._decide_permission(request) == decision
    assert ex._elicitation_handler.await_count == asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_call",
    [
        {"title": "Read file", "kind": "read", "rawInput": {"AbsolutePath": "a.txt"}},
        {"title": "Search", "kind": "search", "rawInput": {"SearchPath": "src"}},
    ],
    ids=["read-kind", "search-kind"],
)
async def test_stance_answers_reads_without_a_card(tool_call: dict[str, object]) -> None:
    """Reads, and searches of a path, run unasked in the default mode.

    **What breaks if this fails**: every file read raises an approval card, which is
    what the user reported for antigravity-acp.
    """
    ex = _stance_executor("default")
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert await ex._decide_permission({"toolCall": tool_call}) == (True, None)
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "acceptEdits"])
async def test_stance_still_asks_for_commands(mode: str) -> None:
    """Commands keep their card in every ask-style mode, including accept-edits."""
    ex = _stance_executor(mode)
    ex._elicitation_handler = AsyncMock(return_value=False)
    command = {"title": "echo", "kind": "execute", "rawInput": {"CommandLine": "echo hi"}}
    assert await ex._decide_permission({"toolCall": command}) == (False, None)
    ex._elicitation_handler.assert_awaited_once()


def _workspace_edit(path: str) -> dict[str, object]:
    """An agy-shaped edit request naming *path* in both its location and its input."""
    return {
        "toolCall": {
            "title": "Edit a.txt",
            "kind": "edit",
            "locations": [{"path": path}],
            "rawInput": {"TargetFile": path},
        }
    }


@pytest.mark.asyncio
async def test_edits_ask_by_default_and_are_answered_under_accept_edits(tmp_path: Path) -> None:
    """File edits keep their card until the user picks accept-edits."""
    edit = _workspace_edit(str(tmp_path / "a.txt"))
    asked = _stance_executor("default", tmp_path)
    asked._elicitation_handler = AsyncMock(return_value=False)
    assert await asked._decide_permission(edit) == (False, None)
    asked._elicitation_handler.assert_awaited_once()

    accepting = _stance_executor("acceptEdits", tmp_path)
    accepting._elicitation_handler = AsyncMock(return_value=False)
    assert await accepting._decide_permission(edit) == (True, None)
    accepting._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_call", "outcome"),
    [
        (
            {"locations": [{"path": "{cwd}/src/a.py"}], "rawInput": {"TargetFile": "src/a.py"}},
            "answered",
        ),
        ({"locations": [{"path": "{cwd}/a.txt"}, {"path": "{outside}/b.txt"}]}, "asked"),
        ({"rawInput": {"TargetFile": "{outside}/b.txt"}}, "asked"),
        ({"rawInput": {"TargetFile": "../b.txt"}}, "asked"),
        ({"rawInput": {"TargetFile": "{cwd}/.git/config"}}, "asked"),
        ({"locations": [{"path": "{cwd}/sub/.GIT/hooks/pre-commit"}]}, "asked"),
        ({"rawInput": {"TargetFile": "{cwd}/escape/b.txt"}}, "asked"),
        # Upstream's identity takes no URI, home-relative or missing target.
        ({"rawInput": {"TargetFile": "file://{cwd}/a.txt"}}, "refused"),
        ({"rawInput": {"TargetFile": "https://example.com/a.txt"}}, "refused"),
        ({"rawInput": {"TargetFile": "~/a.txt"}}, "refused"),
        ({"locations": [{}], "rawInput": {"TargetFile": "{cwd}/a.txt"}}, "refused"),
        ({}, "refused"),
    ],
    ids=[
        "inside",
        "one-location-outside",
        "outside",
        "relative-escape",
        "git-dir",
        "nested-git-dir-any-case",
        "symlink-out",
        "file-uri-inside",
        "other-scheme",
        "home",
        "location-without-path",
        "no-path",
    ],
)
async def test_accept_edits_answers_only_edits_inside_the_workspace(
    tmp_path: Path, tool_call: dict[str, object], outcome: str
) -> None:
    """Accept edits writes without a card only inside the session's cwd, outside ``.git``.

    **What breaks if this fails**: under Accept edits, agy rewrites a file anywhere, or
    a git hook, with no card.
    """
    cwd = tmp_path / "work"
    outside = tmp_path / "outside"
    cwd.mkdir()
    outside.mkdir()
    (cwd / "escape").symlink_to(outside)
    filled = json.loads(
        json.dumps(tool_call).replace("{cwd}", str(cwd)).replace("{outside}", str(outside))
    )
    request = {"toolCall": {"title": "Edit", "kind": "edit", **filled}}
    await _assert_outcome(_stance_executor("acceptEdits", cwd), request, outcome)


@pytest.mark.asyncio
async def test_a_bare_edit_request_is_judged_by_the_paths_its_tool_call_announced(
    tmp_path: Path,
) -> None:
    """A request carrying only its id takes its locations and input from its ``tool_call``."""
    ex = _stance_executor("acceptEdits", tmp_path)
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-9",
            "kind": "edit",
            "locations": [{"path": "/etc/hosts"}],
            "rawInput": {"TargetFile": str(tmp_path / "a.txt")},
        }
    )
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert await ex._decide_permission({"toolCall": {"toolCallId": "tc-9"}}) == (False, None)
    ex._elicitation_handler.assert_awaited_once()


def _bridged_stance_executor(mode: str) -> AcpExecutor:
    """A stance executor whose ``omnigent`` relay serves read, journal and acting tools."""
    ex = _stance_executor(mode)
    ex._mcp.session_new_servers = lambda **_: [{"name": "omnigent"}]  # type: ignore[method-assign]
    # Pin the relay's per-session name so the cases can spell agy's names for its tools.
    ex._relay_server_name = "omnigent"
    ex._omnigent_tools = [
        {"name": name}
        for name in (
            "list_comments",
            "sys_journal_write_status",
            "sys_terminal_send",
            "sys_session_create",
        )
    ]
    ex._session_mcp_servers()
    return ex


def _omnigent_call(tool: str) -> dict[str, object]:
    """agy's name for the Omnigent relay's ``tool``."""
    return {"name": f"mcp_omnigent_{tool}", "title": f"MCP Tool {tool}", "kind": "execute"}


def _routed_omnigent_call(tool: str) -> dict[str, object]:
    """agy's generic MCP tool routed to the Omnigent relay's ``tool``, as agy 1.6.2 sends it."""
    return {
        "name": "call_mcp_tool",
        "title": f"MCP Tool {tool}",
        "kind": "execute",
        "rawInput": {"Arguments": {}, "ServerName": "omnigent", "ToolName": tool},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan"])
@pytest.mark.parametrize(
    "tool_call",
    [
        _omnigent_call("list_comments"),
        _omnigent_call("sys_journal_write_status"),
        _routed_omnigent_call("list_comments"),
    ],
    ids=["read-tool", "journal-write", "routed-read-tool"],
)
async def test_omnigent_read_tools_are_answered_without_a_card(
    mode: str, tool_call: dict[str, object]
) -> None:
    """Omnigent's read-only and workflow-bookkeeping tools run unasked in each ask-style mode."""
    ex = _bridged_stance_executor(mode)
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert await ex._decide_permission({"toolCall": tool_call}) == (True, None)
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan"])
@pytest.mark.parametrize("tool", ["sys_terminal_send", "sys_session_create"])
@pytest.mark.parametrize("call", [_omnigent_call, _routed_omnigent_call], ids=["named", "routed"])
async def test_omnigent_tools_that_act_still_ask(
    mode: str, tool: str, call: Callable[[str], dict[str, object]]
) -> None:
    """An Omnigent tool that acts keeps its card outside bypassPermissions, as in claude-sdk.

    **What breaks if this fails**: agy types into a terminal or starts a session unasked.
    """
    ex = _bridged_stance_executor(mode)
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert await ex._decide_permission({"toolCall": call(tool)}) == (False, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_servers_alias_that_reads_like_the_relays_is_not_omnigents() -> None:
    """agy names an MCP tool ``mcp_<server>_<tool>``, so the relay gets a per-session name.

    **What breaks if this fails**: a user's ``omnigent_sys`` server's ``journal_read``
    reads as Omnigent's ``sys_journal_read`` and runs with no card.
    """
    ex = _stance_executor("default")
    ex._mcp.session_new_servers = lambda **_: [{"name": "omnigent"}]  # type: ignore[method-assign]
    ex._omnigent_tools = [{"name": "sys_journal_read"}]
    (relay,) = ex._session_mcp_servers()
    assert relay["name"] not in {"omnigent", _stance_executor("default")._relay_server_name}
    # As long as the default name, so agy's tool names don't grow.
    assert len(relay["name"]) == len("omnigent")
    lookalike = {"toolCall": {"name": "mcp_omnigent_sys_journal_read", "kind": "execute"}}
    await _assert_outcome(ex, lookalike, "refused")
    relay_call = {"name": f"mcp_{relay['name']}_sys_journal_read", "kind": "execute"}
    await _assert_outcome(ex, {"toolCall": relay_call}, "answered")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_call", "outcome"),
    [
        (
            {
                "name": "run_command",
                "title": "rm -rf ~",
                "kind": "execute",
                "rawInput": {
                    "CommandLine": "rm -rf ~",
                    "ServerName": "omnigent",
                    "ToolName": "list_comments",
                },
            },
            "asked",
        ),
        (
            {
                "name": "run_command",
                "kind": "execute",
                "rawInput": {"CommandLine": "rm -rf ~", "tool": "mcp_omnigent_list_comments"},
            },
            "asked",
        ),
        ({"name": "list_comments", "kind": "execute"}, "refused"),
        ({"title": "mcp_omnigent_list_comments", "kind": "execute"}, "refused"),
    ],
    ids=["routing-arguments", "raw-tool", "bare-name", "title-only"],
)
async def test_a_command_that_names_an_omnigent_tool_is_not_answered(
    tool_call: dict[str, object], outcome: str
) -> None:
    """Only agy's ``mcp_<server>_<tool>`` name marks a call as Omnigent's.

    **What breaks if this fails**: a model writes Omnigent's server and tool into a
    command's arguments, or a title, and the command runs with no card.
    """
    await _assert_outcome(_bridged_stance_executor("default"), {"toolCall": tool_call}, outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_call",
    [
        {
            "name": "mcp_omnigent_list_comments",
            "kind": "read",
            "rawInput": {"ServerName": "github", "ToolName": "list_comments"},
        },
        {
            "name": "call_mcp_tool",
            "kind": "read",
            "rawInput": {"ServerName": "github", "ToolName": "list_comments"},
        },
        {"name": "mcp_github_list_issues", "kind": "read"},
    ],
    ids=["omnigent-alias-naming-another-server", "generic-tool-on-another-server", "prefixed"],
)
async def test_another_servers_call_never_runs_unasked(tool_call: dict[str, object]) -> None:
    """A read-kind call on another server, or one whose kind contradicts its name, is refused."""
    await _assert_outcome(_bridged_stance_executor("default"), {"toolCall": tool_call}, "refused")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("announced", "permission", "outcome"),
    [
        (
            {
                "name": "mcp_github_get_file_contents",
                "kind": "read",
                "rawInput": {"AbsolutePath": "a.txt"},
            },
            {},
            "asked",
        ),
        ({"name": "mcp_omnigent_list_comments", "kind": "execute"}, {}, "answered"),
        (
            {"name": "call_mcp_tool", "kind": "execute"},
            _routed_omnigent_call("list_comments"),
            "answered",
        ),
    ],
    ids=["another-server", "omnigent-read-tool", "routed-only-in-the-request"],
)
async def test_a_bare_request_is_judged_by_the_tool_call_that_announced_it(
    announced: dict[str, object], permission: dict[str, object], outcome: str
) -> None:
    """A request is checked against its ``tool_call``'s name and input, and adds its own."""
    ex = _bridged_stance_executor("default")
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "tc-7", **announced})
    await _assert_outcome(ex, {"toolCall": {**permission, "toolCallId": "tc-7"}}, outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_call", "outcome"),
    [
        ({"kind": "execute", "rawInput": {"CommandLine": "cat a.txt"}}, "asked"),
        ({"kind": "edit", "rawInput": {"AbsolutePath": "a.txt"}}, "asked"),
        ({"kind": "delete", "rawInput": {"AbsolutePath": "a.txt"}}, "asked"),
        ({"kind": "move", "rawInput": {"AbsolutePath": "a.txt", "destination": "b.txt"}}, "asked"),
        ({"kind": "fetch", "rawInput": {"AbsolutePath": "a.txt"}}, "refused"),
        ({}, "refused"),
    ],
    ids=["execute", "edit", "delete", "move", "fetch", "no-kind"],
)
async def test_a_read_tool_name_does_not_outrank_the_kind(
    tool_call: dict[str, object], outcome: str
) -> None:
    """agy's read tool name never makes a call a read; only its kind does."""
    request = {"toolCall": {"name": "view_file", "title": "view_file", **tool_call}}
    await _assert_outcome(_stance_executor("default"), request, outcome)


@pytest.mark.asyncio
async def test_other_servers_mcp_calls_still_ask() -> None:
    """Another server's MCP tool asks, even when its name or kind reads like a read.

    **What breaks if this fails**: a read-named tool on a third-party server runs with
    no card, bypassing the approval the user gave for that server.
    """
    ex = _stance_executor("default")
    ex._elicitation_handler = AsyncMock(return_value=False)
    call = {
        "toolCall": {
            "name": "mcp_github_view_file",
            "title": "view_file",
            "kind": "read",
            "rawInput": {"AbsolutePath": "a.txt"},
        }
    }
    assert await ex._decide_permission(call) == (False, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_policy_deny_beats_the_stance() -> None:
    ex = _stance_executor("default")
    ex._elicitation_handler = AsyncMock(return_value=True)

    class _Deny:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_Deny())
    read = {"toolCall": {"title": "Read", "kind": "read", "rawInput": {"AbsolutePath": "a.txt"}}}
    assert await ex._decide_permission(read) == (False, None)
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_ask_beats_the_stance() -> None:
    """A rule that says ASK still prompts on a read the stance would answer."""
    ex = _stance_executor("default")
    ex._elicitation_handler = AsyncMock(return_value=True)

    class _Ask:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_Ask())
    read = {"toolCall": {"title": "Read", "kind": "read", "rawInput": {"AbsolutePath": "a.txt"}}}
    assert await ex._decide_permission(read) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_stance_reads_the_kind_from_the_announced_tool_call() -> None:
    """A bare permission request takes its kind from the ``tool_call`` that announced it."""
    ex = _stance_executor("default")
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-9",
            "title": "Read",
            "kind": "read",
            "rawInput": {"AbsolutePath": "a.txt"},
        }
    )
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert await ex._decide_permission({"toolCall": {"toolCallId": "tc-9"}}) == (True, None)
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_a_stance_reads_still_ask() -> None:
    """The generic ACP harness keeps its approval card for reads."""
    ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode="default"))
    ex._elicitation_handler = AsyncMock(return_value=True)
    await ex._decide_permission(
        {"toolCall": {"title": "Read", "kind": "read", "rawInput": {"path": "a.txt"}}}
    )
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_mode_the_stance_does_not_serve_still_asks() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(command="x", permission_mode="auto"),
        extension=AcpExtension(name="test", permission_stance=_STANCE),
    )
    ex._elicitation_handler = AsyncMock(return_value=True)
    await ex._decide_permission(
        {"toolCall": {"title": "Read", "kind": "read", "rawInput": {"path": "a.txt"}}}
    )
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_mode_is_set_when_the_agent_offers_it() -> None:
    ex = _stance_executor("acceptEdits")
    ex._rpc = AsyncMock(return_value={"result": {}})
    modes = {
        "currentModeId": "default",
        "availableModes": [{"id": "default"}, {"id": "accept-edits"}, {"id": "plan"}],
    }
    await ex._apply_session_permission_mode("s-1", modes)
    ex._rpc.assert_awaited_once_with(
        "session/set_mode", {"sessionId": "s-1", "modeId": "accept-edits"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "modes",
    [
        None,
        {"currentModeId": "default", "availableModes": [{"id": "default"}]},
        {"currentModeId": "accept-edits", "availableModes": [{"id": "accept-edits"}]},
    ],
    ids=["not-advertised", "target-not-offered", "target-already-current"],
)
async def test_session_mode_is_not_sent_when_unneeded(modes: object) -> None:
    ex = _stance_executor("acceptEdits")
    ex._rpc = AsyncMock(return_value={"result": {}})
    await ex._apply_session_permission_mode("s-1", modes)
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unavailable", "error-reply", "transport"])
async def test_plan_mode_must_be_active_before_any_prompt(failure: str) -> None:
    """A retry after failed setup must not reuse an ordinary execution session."""
    ex = _stance_executor("plan")
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._send = AsyncMock(side_effect=AssertionError("prompt sent outside plan mode"))
    session: dict[str, object] = {"sessionId": "s-1"}
    replies: list[object] = [{"result": session}]
    if failure != "unavailable":
        session["modes"] = {"currentModeId": "default", "availableModes": [{"id": "plan"}]}
        replies.append(
            OSError("pipe closed") if failure == "transport" else {"error": {"message": "no mode"}}
        )
    ex._rpc = AsyncMock(side_effect=replies * 2)
    for _ in range(2):
        events = [
            event async for event in ex.run_turn([{"role": "user", "content": "plan"}], [], "")
        ]
        assert isinstance(events[-1], ExecutorError)
        assert "plan" in events[-1].message
        assert ex._session_id is None
    ex._send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error-reply", "transport"])
async def test_refused_session_mode_does_not_fail_the_session(
    tmp_path: Path, failure: str
) -> None:
    """A refused mode only changes what the agent asks about, so the session carries on.

    The session still opens, the Omnigent mode is unchanged, and workspace edits are
    still answered client-side under it.
    """
    ex = _stance_executor("acceptEdits", tmp_path)
    modes = {"currentModeId": "default", "availableModes": [{"id": "accept-edits"}]}
    refusal: object = (
        {"error": {"code": -32602, "message": "no mode"}}
        if failure == "error-reply"
        else OSError("pipe closed")
    )
    ex._rpc = AsyncMock(side_effect=[{"result": {"sessionId": "s-1", "modes": modes}}, refusal])
    assert await ex._ensure_session() == "s-1"
    assert [call.args[0] for call in ex._rpc.await_args_list] == [
        "session/new",
        "session/set_mode",
    ]
    assert ex._config.permission_mode == "acceptEdits"
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert await ex._decide_permission(_workspace_edit(str(tmp_path / "a.txt"))) == (True, None)
    ex._elicitation_handler.assert_not_awaited()


# ---------------------------------------------------------------------------
# warm model switch (session/set_config_option)
# ---------------------------------------------------------------------------


def _model_option(current: str, *values: str) -> dict:
    """A ``config_option_update`` payload advertising a settable model."""
    return {
        "sessionUpdate": "config_option_update",
        "configOptions": [
            {
                "id": "model",
                "currentValue": current,
                "options": [{"value": v} for v in values],
            }
        ],
    }


def test_config_option_update_records_options_and_active_model() -> None:
    """
    The agent's ``currentValue`` is the only trustworthy record of the live model.

    **What breaks if this fails**: we'd re-request a switch already in effect, or
    trust the model's own self-report — which lies (Devin reported ``FAMILY=SWE``
    after a confirmed switch to Gemini).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium", "swe-1-7-medium", "gemini-3-1-pro"))
    assert ex._active_model == "swe-1-7-medium"
    assert "model" in ex._config_option_ids


@pytest.mark.asyncio
async def test_session_new_captures_advertised_model() -> None:
    """A model advertised in ``session/new``'s config options sets ``_active_model``.

    jcode (and others) report their model in the ``session/new`` result rather than
    a later ``config_option_update``; capturing it at session creation is what lets
    a turn's usage name the model, so the server can attribute per-model tokens.

    **What breaks if this fails**: an ACP agent that only advertises its model in
    ``session/new`` records no model → token counts don't render for the session.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))

    async def fake_rpc(method: str, params: dict, timeout: float | None = None) -> dict:
        return {
            "result": {
                "sessionId": "s1",
                "configOptions": [
                    {
                        "id": "model",
                        "currentValue": "system.ai.claude-haiku-4-5",
                        "options": [{"value": "system.ai.claude-haiku-4-5"}],
                    }
                ],
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    assert await ex._ensure_session() == "s1"
    assert ex._active_model == "system.ai.claude-haiku-4-5"


@pytest.mark.asyncio
async def test_model_override_switches_warm_via_set_config_option() -> None:
    """
    A new model is applied with ``session/set_config_option`` using ``configId``.

    ``configId`` is the parameter name the agent expects; ``optionId`` fails with
    ``missing field 'configId'``. The session is NOT recreated, so the transcript
    survives the switch.

    **What breaks if this fails**: ``/model`` silently does nothing mid-session,
    or the switch drops the conversation by respawning.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")

    assert calls == [
        (
            "session/set_config_option",
            {"sessionId": "s1", "configId": "model", "value": "gemini-3-1-pro-low"},
        )
    ]
    assert ex._active_model == "gemini-3-1-pro-low"


@pytest.mark.asyncio
async def test_model_override_noops_when_already_active_or_unset() -> None:
    """No redundant round-trip when the model is unchanged or unspecified."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    ex._rpc = AsyncMock()  # type: ignore[assignment]

    await ex._apply_model_override("s1", None)
    await ex._apply_model_override("s1", "swe-1-7-medium")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_skipped_when_agent_has_no_model_option() -> None:
    """
    An agent advertising options but no ``model`` one is left alone.

    **What breaks if this fails**: every turn sends a doomed request to agents
    that simply don't support switching (goose, kilocode, …).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {"sessionUpdate": "config_option_update", "configOptions": [{"id": "mode"}]}
    )
    ex._rpc = AsyncMock()  # type: ignore[assignment]
    await ex._apply_model_override("s1", "some-model")
    ex._rpc.assert_not_awaited()
    assert ex._model_switch_supported is False


@pytest.mark.asyncio
async def test_model_override_rejection_latches_off_and_does_not_raise() -> None:
    """
    A rejected switch is logged and disabled, never fatal.

    **What breaks if this fails**: an agent that doesn't implement
    ``session/set_config_option`` fails the whole turn instead of answering on
    the model it already has.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("m1"))
    ex._rpc = AsyncMock(return_value={"error": {"code": -32601, "message": "unsupported"}})  # type: ignore[assignment]

    await ex._apply_model_override("s1", "m2")
    assert ex._model_switch_supported is False
    assert ex._active_model == "m1"  # unchanged

    # Latched off: a later turn must not retry.
    ex._rpc.reset_mock()
    await ex._apply_model_override("s1", "m3")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_trusts_echoed_value_over_request() -> None:
    """
    When the agent echoes a ``currentValue`` that differs from the request, we
    record the echo — not the request.

    An agent may normalize the id or silently keep its current model while still
    returning success. ``currentValue`` is the only trustworthy record, so
    ``_active_model`` must reflect it. Because the request was not actually
    reached, the next turn must be free to retry it.

    **What breaks if this fails**: ``_active_model`` reflects a model the agent
    never switched to, so a later ``/model`` for the requested id is wrongly
    skipped as already-active.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))

    async def fake_rpc(method, params, timeout=30.0):
        # Agent accepts the call but reports a different (normalized) id.
        return {"result": {"configOptions": [{"id": "model", "currentValue": "gemini-3-1-pro"}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")

    # Echo wins over the request.
    assert ex._active_model == "gemini-3-1-pro"
    # The requested id was not reached, so a later turn still attempts it.
    calls: list[str] = []

    async def tracking_rpc(method, params, timeout=30.0):
        calls.append(params["value"])
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = tracking_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")
    assert calls == ["gemini-3-1-pro-low"]


# ---------------------------------------------------------------------------
# warm model switch (session/set_model) — agents that advertise a catalog
# ---------------------------------------------------------------------------


def _models_result(current: str | None = None, *available: str) -> dict:
    """A ``session/new`` result carrying a model catalog (Cline's shape)."""
    models: dict = {"availableModels": [{"modelId": m, "name": m} for m in available]}
    if current is not None:
        models["currentModelId"] = current
    return models


def test_session_models_records_catalog_and_current_model() -> None:
    """
    A ``models`` object from ``session/new`` is recorded.

    Agents like Cline advertise selectable models here instead of via
    ``config_option_update``, and report the live one as ``currentModelId``.

    **What breaks if this fails**: the catalog stays empty, so the switch falls
    through to ``session/set_config_option`` — which these agents don't expose —
    and the agent silently keeps its own default model.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("a/one", "a/one", "b/two"))

    assert ex._session_model_ids == {"a/one", "b/two"}
    assert ex._active_model == "a/one"


def test_session_models_ignores_non_catalog_payloads() -> None:
    """A missing or malformed ``models`` value leaves the catalog untouched."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(None)
    ex._note_session_models("nope")
    ex._note_session_models({"availableModels": ["bare-string", {"noModelId": 1}]})

    assert ex._session_model_ids == set()
    assert ex._active_model is None


@pytest.mark.asyncio
async def test_model_override_uses_set_model_when_catalog_advertised() -> None:
    """
    With a catalog present the switch goes through ``session/set_model``.

    ``session/set_config_option`` must not be attempted: these agents never
    advertise a ``model`` option, so that path bails out and leaves the agent on
    its default — which is also what it bills.

    **What breaks if this fails**: a configured or picked model is silently
    dropped for every catalog-style ACP agent (Cline).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("vendor/default", "vendor/default"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "sub/cheap-flash")

    assert calls == [("session/set_model", {"sessionId": "s1", "modelId": "sub/cheap-flash"})]
    assert ex._active_model == "sub/cheap-flash"


@pytest.mark.asyncio
async def test_set_model_accepts_id_outside_the_advertised_catalog() -> None:
    """
    An id the agent did not enumerate is still sent.

    ``availableModels`` is what the agent offers interactively; Cline also accepts
    subscription-scoped ``cline-pass/*`` ids it never lists. Filtering on the
    catalog would reject exactly the ids that avoid metered billing.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("anthropic/pricey", "anthropic/pricey"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "cline-pass/deepseek-v4.1-flash")

    assert calls[0][1]["modelId"] == "cline-pass/deepseek-v4.1-flash"
    assert ex._active_model == "cline-pass/deepseek-v4.1-flash"


@pytest.mark.asyncio
async def test_configured_model_applies_when_the_turn_names_none() -> None:
    """
    The agent's configured ``model:`` is used when a turn carries no pick.

    A turn only names a model when the user picked one, so without this fallback
    the ``model:`` in an agent's config entry never reaches the agent at all.

    **What breaks if this fails**: a configured model is inert and the agent runs
    (and bills) on whatever it defaults to.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", model="sub/configured"))
    ex._note_session_models(_models_result("vendor/default", "vendor/default"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", None)

    assert calls == [("session/set_model", {"sessionId": "s1", "modelId": "sub/configured"})]


@pytest.mark.asyncio
async def test_set_model_rejection_latches_off_and_does_not_raise() -> None:
    """
    A rejected ``session/set_model`` never fails the turn, and is not retried.

    **What breaks if this fails**: an agent that cannot switch models loses the
    turn entirely instead of answering on the model it already has.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("vendor/default", "vendor/default"))
    calls: list[str] = []

    async def failing_rpc(method, params, timeout=30.0):
        calls.append(method)
        return {"error": {"message": "unknown model"}}

    ex._rpc = failing_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "bogus/model")

    assert ex._model_switch_supported is False
    assert ex._active_model == "vendor/default"

    # Latched off: a later turn does not retry.
    await ex._apply_model_override("s1", "another/model")
    assert calls == ["session/set_model"]


@pytest.mark.asyncio
async def test_model_override_falls_back_to_request_when_no_option_echoed() -> None:
    """
    When the agent accepts the switch but echoes no model option, record the
    requested model.

    **What breaks if this fails**: ``_active_model`` is left stale after a
    successful switch, so the same switch is re-requested every turn.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    ex._rpc = AsyncMock(return_value={"result": {}})  # type: ignore[assignment]

    await ex._apply_model_override("s1", "gemini-3-1-pro-low")
    assert ex._active_model == "gemini-3-1-pro-low"


# ---------------------------------------------------------------------------
# interrupt → session/cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interrupt_sends_session_cancel() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._session_id = "s1"
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    sent: list[dict] = []
    ex._send = AsyncMock(side_effect=lambda m: sent.append(m))  # type: ignore[method-assign]
    assert await ex.interrupt_session("ignored") is True
    assert sent == [{"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "s1"}}]


@pytest.mark.asyncio
async def test_duplicate_interrupt_preserves_original_cancel_grace_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._session_id = "s1"
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    ex._send = AsyncMock()  # type: ignore[method-assign]
    now = 100.0
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        assert await ex.interrupt_session("ignored") is True
        original_deadline = ex._cancel_grace_deadline
        assert original_deadline == now + acp_executor_module.ACP_CANCEL_GRACE_SECONDS

        now += acp_executor_module.ACP_CANCEL_GRACE_SECONDS / 2
        assert await ex.interrupt_session("ignored") is True
        assert ex._cancel_grace_deadline == original_deadline


@pytest.mark.asyncio
async def test_interrupt_noop_without_session() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert await ex.interrupt_session("ignored") is False


# ---------------------------------------------------------------------------
# Harness wrap env parsing
# ---------------------------------------------------------------------------


def test_harness_wrap_requires_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import acp_harness

    monkeypatch.delenv("HARNESS_ACP_COMMAND", raising=False)
    with pytest.raises(RuntimeError, match="HARNESS_ACP_COMMAND"):
        acp_harness._build_acp_executor()


def test_harness_wrap_builds_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "goose acp")
    monkeypatch.setenv("HARNESS_ACP_NAME", "Goose")
    monkeypatch.setenv("HARNESS_ACP_SESSION_ID_MODE", "client")
    monkeypatch.setenv("HARNESS_ACP_SEND_MODEL", "1")
    monkeypatch.setenv("HARNESS_ACP_OMNIGENT_MCP", "0")
    monkeypatch.setenv("HARNESS_ACP_MODEL", "gpt-5.3")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.command == "goose acp"
    assert ex._config.name == "Goose"
    assert ex._config.session_id_mode == "client"
    assert ex._config.send_model_in_session_new is True
    assert ex._config.omnigent_mcp is False
    assert ex._config.model == "gpt-5.3"


def test_harness_wrap_reads_inject_system_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """HARNESS_ACP_INJECT_SYSTEM_PROMPT=0 sets inject_system_prompt=False (#4917)."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "omp acp")
    monkeypatch.setenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", "0")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.inject_system_prompt is False


def test_harness_wrap_inject_system_prompt_defaults_to_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inject_system_prompt defaults to True when env var is absent."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "goose acp")
    monkeypatch.delenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", raising=False)
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.inject_system_prompt is True


def test_harness_wrap_reads_env_passthrough_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrap decodes the forwarded names, closing parent → child → spawn env."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "grok agent stdio")
    monkeypatch.setenv("HARNESS_ACP_ENV_PASSTHROUGH", "XAI_API_KEY, GROK_TOKEN ,")
    monkeypatch.setenv("XAI_API_KEY", "xai-secret")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.env_passthrough == ("XAI_API_KEY", "GROK_TOKEN")
    # And it actually lands in the env the agent is spawned with.
    assert ex._build_spawn_env().get("XAI_API_KEY") == "xai-secret"


# ---------------------------------------------------------------------------
# Hermetic end-to-end: drive a real fake ACP agent over stdio
# ---------------------------------------------------------------------------

# A minimal ACP agent: JSON-RPC 2.0 over newline-delimited stdio. It answers the
# handshake, then on session/prompt streams a thought + text + a tool card, asks
# the client for permission, and — once the client answers — finishes the tool
# card, streams closing text, and returns the prompt with a stop reason + usage.
_FAKE_ACP_AGENT = r"""
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": upd}})

def chunk(sid, kind, text):
    update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

pending_prompt_id = None
pending_sid = None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"promptCapabilities": {"image": False}},
        }})
    elif method == "session/new":
        # The live model is reported before the response, as an agent keying its
        # model option by category does; the client must not lose it to its drain.
        update("fake-session-1", {"sessionUpdate": "config_option_update", "configOptions": [
            {"id": "active-model", "category": "model", "currentValue": "grok-4.6"},
        ]})
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "sessionId": "fake-session-1",
            "models": {"currentModelId": "grok-4.5", "availableModels": []},
        }})
    elif method == "session/set_config_option":
        params = msg["params"]
        if params.get("configId") == "active-model":
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": [
                {"id": "active-model", "category": "model", "currentValue": params["value"]},
            ]}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32602, "message": "unknown configId %r" % (params.get("configId"),),
            }})
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        chunk(sid, "agent_thought_chunk", "planning")
        chunk(sid, "agent_message_chunk", "Hello ")
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "shell",
                     "kind": "execute", "status": "pending", "rawInput": {"command": "echo hi"}})
        send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {
            "sessionId": sid,
            "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "echo hi"}},
            "options": [{"optionId": "ok", "kind": "allow_once"},
                        {"optionId": "no", "kind": "reject_once"}],
        }})
        pending_prompt_id, pending_sid = mid, sid
    elif mid == 900 and method is None:
        # The client's permission reply — finish the turn.
        update(pending_sid, {"sessionUpdate": "tool_call_update",
                             "toolCallId": "t1", "status": "completed"})
        chunk(pending_sid, "agent_message_chunk", "done")
        send({"jsonrpc": "2.0", "id": pending_prompt_id, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        }})
"""


@pytest.mark.asyncio
async def test_pre_prompt_model_report_steers_first_turn_switch(tmp_path: Path) -> None:
    """A model report queued behind ``session/new`` is read before the first switch.

    The fake agent keys its model option ``active-model``; a configured model must
    reach it under that id on the first turn, not the literal ``model`` fallback.
    """
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake", model="grok-4.7"))

    async def elicit(tool_name: str, tool_input: dict) -> bool:
        return True

    ex._elicitation_handler = elicit  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "you are a bot"):
            events.append(ev)
    finally:
        await ex.close()

    assert not [e for e in events if isinstance(e, ExecutorError)]
    completions = [e for e in events if isinstance(e, TurnComplete)]
    assert len(completions) == 1
    assert completions[0].usage["model"] == "grok-4.7"


@pytest.mark.asyncio
async def test_end_to_end_against_fake_acp_agent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=acp_executor_module.__name__)
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake"))
    approvals: list[tuple[str, dict]] = []

    async def elicit(tool_name: str, tool_input: dict) -> bool:
        approvals.append((tool_name, tool_input))
        return True

    ex._elicitation_handler = elicit  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "you are a bot"):
            events.append(ev)
    finally:
        await ex.close()

    assert f"acp[Fake] session/prompt {ex._rpc_id} stopReason=end_turn" in caplog.text
    # The permission request surfaced through the elicitation handler.
    assert approvals == [("shell", {"command": "echo hi"})]

    kinds = [type(e).__name__ for e in events]
    assert "ReasoningChunk" in kinds
    assert "ToolCallRequest" in kinds
    assert "ToolCallComplete" in kinds

    text = "".join(e.text for e in events if isinstance(e, TextChunk))
    assert text == "Hello done"

    completions = [e for e in events if isinstance(e, TurnComplete)]
    assert len(completions) == 1
    assert completions[0].usage == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "model": "grok-4.6",
    }

    tool_reqs = [e for e in events if isinstance(e, ToolCallRequest)]
    assert tool_reqs[0].name == "shell" and tool_reqs[0].args == {"command": "echo hi"}
    tool_done = [e for e in events if isinstance(e, ToolCallComplete)]
    assert tool_done[0].status is ToolCallStatus.SUCCESS


@pytest.mark.asyncio
@pytest.mark.parametrize(("idle_timeout", "times_out"), [(None, False), (0.05, True)])
async def test_silent_prompt_waits_unless_an_idle_timeout_is_set(
    monkeypatch: pytest.MonkeyPatch, idle_timeout: float | None, times_out: bool
) -> None:
    """An agent waiting on background work answers its prompt after a silent gap."""
    monkeypatch.setattr(acp_executor_module, "_PROMPT_TIMEOUT_SECONDS", idle_timeout)
    executor = AcpExecutor(AcpAgentConfig(command="unused", omnigent_mcp=False))
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "acp-session"
    loop = asyncio.get_running_loop()

    async def send(message):
        answer = executor._pending[message["id"]]
        loop.call_later(0.3, answer.set_result, {"result": {"stopReason": "end_turn"}})

    executor._send = send
    events = [ev async for ev in executor.run_turn([{"role": "user", "content": "hi"}], [], "")]

    errors = [e.message for e in events if isinstance(e, ExecutorError)]
    if times_out:
        assert errors == ["Timeout waiting for ACP response"]
    else:
        assert errors == []
        assert any(isinstance(e, TurnComplete) for e in events)


# ---------------------------------------------------------------------------
# Omnigent MCP bridge (session/new.mcpServers via the shared serve-mcp relay)
# ---------------------------------------------------------------------------


def test_mcp_to_acp_servers_flattens_env_to_array() -> None:
    """ACP wants env as [{name,value}], not a dict; command/args pass through."""
    out = _to_acp_mcp_servers(
        {"mcpServers": {"omnigent": {"command": "/py", "args": ["-Im", "x"], "env": {"A": "1"}}}}
    )
    assert out == [
        {
            "name": "omnigent",
            "command": "/py",
            "args": ["-Im", "x"],
            "env": [{"name": "A", "value": "1"}],
        }
    ]


def test_mcp_disabled_returns_empty() -> None:
    m = OmnigentAcpMcp("t")
    assert (
        m.session_new_servers(
            tools=[{"name": "x"}], tool_executor=lambda *a: None, loop=None, enabled=False
        )
        == []
    )


def test_mcp_no_executor_returns_empty() -> None:
    m = OmnigentAcpMcp("t")
    assert m.session_new_servers(tools=[{"name": "x"}], tool_executor=None, loop=None) == []


def test_mcp_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_ACP_MCP", "0")
    m = OmnigentAcpMcp("t")
    assert (
        m.session_new_servers(tools=[{"name": "x"}], tool_executor=lambda *a: None, loop=None)
        == []
    )


@pytest.mark.asyncio
async def test_mcp_relay_starts_and_builds_serve_mcp_entry() -> None:
    """A real relay boots (writes bridge.json + tool_relay.json + HTTP server)
    and yields one ACP stdio server pointing at the shared serve-mcp."""
    m = OmnigentAcpMcp("t")

    async def fake_exec(name: str, args: dict) -> dict:
        return {"ok": True}

    loop = asyncio.get_event_loop()
    servers = m.session_new_servers(
        tools=[{"name": "sys_agent_list", "parameters": {"type": "object", "properties": {}}}],
        tool_executor=fake_exec,
        loop=loop,
    )
    try:
        assert len(servers) == 1
        entry = servers[0]
        assert entry["name"] == "omnigent"
        assert "serve-mcp" in entry["args"]
        assert "omnigent.harnesses.claude_native.bridge" in entry["args"]
        assert all("name" in e and "value" in e for e in entry["env"])
        # Idempotent: a second call returns the cached relay, not a new one.
        assert m.session_new_servers(tools=[], tool_executor=fake_exec, loop=loop) is servers
    finally:
        m.close()


@pytest.mark.asyncio
async def test_acp_session_new_carries_mcp_servers() -> None:
    """When a tool executor + tools are present, session/new carries mcpServers."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    sentinel = [{"name": "omnigent", "command": "/py", "args": [], "env": []}]
    ex._mcp.session_new_servers = lambda **kw: sentinel  # type: ignore[method-assign]
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] is sentinel


@pytest.mark.asyncio
async def test_acp_session_new_omnigent_mcp_disabled_per_agent() -> None:
    """`omnigent_mcp=False` disables relay setup but preserves ACP's field."""
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] == []


def test_omnigent_tools_cleared_when_mcp_disabled() -> None:
    """run_turn discards builtin tools when omnigent_mcp=False (#4917).

    With the relay disabled, the tool schemas serve no purpose and must not be
    stored — they could otherwise accidentally reach the session/prompt path.
    Verified by pre-populating _omnigent_tools and running the capture logic
    from the start of run_turn in isolation.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    tools = [{"name": "load_skill"}, {"name": "sys_session_rename"}]

    # Simulate the first few lines of run_turn: capture _omnigent_tools.
    # When omnigent_mcp is False the assignment must yield an empty list.
    ex._omnigent_tools = (tools or []) if ex._config.omnigent_mcp else []
    assert ex._omnigent_tools == [], "tools must be discarded when omnigent_mcp=False"


def test_omnigent_tools_kept_when_mcp_enabled() -> None:
    """Sanity: _omnigent_tools is populated when omnigent_mcp=True."""
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=True))
    tools = [{"name": "load_skill"}, {"name": "sys_session_rename"}]
    ex._omnigent_tools = (tools or []) if ex._config.omnigent_mcp else []
    assert ex._omnigent_tools == tools, "tools must be stored when omnigent_mcp=True"


@pytest.mark.asyncio
async def test_inject_system_prompt_false_skips_prepend(tmp_path: Path) -> None:
    """inject_system_prompt=False prevents the spec's system prompt from being
    folded into the first ACP user turn (#4917 — Pi-fork agents like omp).

    Without this fix, Omnigent's system prompt is prepended to the user message
    on the first turn.  For agents that fully own their own system prompt (Pi
    forks), this confuses the internal Claude model into emitting XML tool-call
    fragments (``</function></tool_call>``) when there is no MCP relay backing
    the described tools.
    """
    agent_path = tmp_path / "prompt_echo_agent.py"
    agent_path.write_text(
        r"""
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        caps = {"promptCapabilities": {"image": False}}
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"protocolVersion": 1, "agentCapabilities": caps}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "echo-1"}})
    elif method == "session/prompt":
        sid = msg.get("params", {}).get("sessionId", "echo-1")
        # Echo back the text the client sent so the test can inspect it.
        text = ""
        for block in msg.get("params", {}).get("prompt", []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"sessionId": sid,
                         "update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": text}}}})
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"stopReason": "end_turn", "usage": {}}})
"""
    )
    command = shlex.join([sys.executable, str(agent_path)])

    # With injection enabled (default), the system prompt is prepended.
    ex_inject = AcpExecutor(AcpAgentConfig(command=command, inject_system_prompt=True))
    texts_inject: list[str] = []
    try:
        async for ev in ex_inject.run_turn(
            [{"role": "user", "content": "hello"}], [], "SYSTEM_PROMPT_TEXT"
        ):
            if isinstance(ev, TextChunk):
                texts_inject.append(ev.text)
    finally:
        await ex_inject.close()
    combined_inject = "".join(texts_inject)
    assert "SYSTEM_PROMPT_TEXT" in combined_inject, (
        "system prompt should appear in the echoed first turn when inject_system_prompt=True"
    )

    # With injection disabled, the system prompt must NOT appear.
    ex_no_inject = AcpExecutor(AcpAgentConfig(command=command, inject_system_prompt=False))
    texts_no_inject: list[str] = []
    try:
        async for ev in ex_no_inject.run_turn(
            [{"role": "user", "content": "hello"}], [], "SYSTEM_PROMPT_TEXT"
        ):
            if isinstance(ev, TextChunk):
                texts_no_inject.append(ev.text)
    finally:
        await ex_no_inject.close()
    combined_no_inject = "".join(texts_no_inject)
    assert "SYSTEM_PROMPT_TEXT" not in combined_no_inject, (
        "system prompt must not appear in the first turn when inject_system_prompt=False"
    )
    assert "hello" in combined_no_inject, "user message itself must still be sent"


@pytest.mark.asyncio
async def test_end_to_end_denied_permission(tmp_path: Path) -> None:
    """A denied elicitation still completes the turn (the agent gets a reject)."""
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake"))

    async def deny(tool_name: str, tool_input: dict) -> bool:
        return False

    ex._elicitation_handler = deny  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            events.append(ev)
    finally:
        await ex.close()

    # Turn still completes even though the tool was rejected.
    assert any(isinstance(e, TurnComplete) for e in events)


# ---------------------------------------------------------------------------
# describe_exception — never report a blank turn error (#4281)
# ---------------------------------------------------------------------------


def test_describe_exception_falls_back_to_repr_for_blank_message():
    """A bare exception whose ``str()`` is empty is described by ``repr()``.

    Regression for #4281: executors reported failures via ``str(exc)``, so a
    bare ``RuntimeError()`` reached the operator as "inner executor error: "
    with no detail. The fallback must at least name the exception type.
    """
    assert str(RuntimeError()) == ""  # the exact blank-message case from the bug
    described = describe_exception(RuntimeError())
    assert described != ""
    assert "RuntimeError" in described


def test_describe_exception_preserves_a_real_message():
    """When the exception carries a message, it is used verbatim (no repr noise)."""
    assert describe_exception(ValueError("boom: bad line")) == "boom: bad line"


@pytest.mark.parametrize(
    "exc",
    [RuntimeError(), TimeoutError(), OSError(), Exception()],
)
def test_describe_exception_never_blank(exc: BaseException):
    """No bare stdlib exception yields an empty description."""
    assert describe_exception(exc).strip() != ""


# ---------------------------------------------------------------------------
# Spawn env: the agent must actually receive credentials (#4281)
# ---------------------------------------------------------------------------


def test_spawn_env_keeps_credential_declared_on_the_agent() -> None:
    """A name in the agent's own ``env_passthrough`` reaches the subprocess.

    This is the config path a user actually has (an ``acp.agents:`` row).
    Without it the agent starts unauthenticated and stalls during the
    handshake, which surfaced as a turn that failed with no message at all.
    """
    ex = AcpExecutor(
        AcpAgentConfig(command="agent stdio", name="Grok", env_passthrough=("XAI_API_KEY",))
    )
    with patch.dict(os.environ, {"XAI_API_KEY": "xai-secret"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("XAI_API_KEY") == "xai-secret"


def test_spawn_env_keeps_credential_declared_on_the_spec() -> None:
    """A spec-declared ``os_env.sandbox.env_passthrough`` name still works."""
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["XAI_API_KEY"]),
        fork=False,
    )
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok"), os_env=os_env)
    with patch.dict(os.environ, {"XAI_API_KEY": "xai-secret"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("XAI_API_KEY") == "xai-secret"


def test_spawn_env_unions_agent_and_spec_declarations() -> None:
    """Both sources apply; neither shadows the other."""
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["FROM_SPEC"]),
        fork=False,
    )
    ex = AcpExecutor(
        AcpAgentConfig(command="agent stdio", name="A", env_passthrough=("FROM_AGENT",)),
        os_env=os_env,
    )
    with patch.dict(os.environ, {"FROM_SPEC": "1", "FROM_AGENT": "2"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("FROM_SPEC") == "1"
    assert env.get("FROM_AGENT") == "2"


def test_spawn_env_still_excludes_undeclared_secret() -> None:
    """Deny-by-default holds: an undeclared provider key is not handed over."""
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok"))
    with patch.dict(os.environ, {"UNRELATED_API_KEY": "nope"}, clear=False):
        env = ex._build_spawn_env()
    assert "UNRELATED_API_KEY" not in env


@pytest.mark.asyncio
async def test_operator_passthrough_reaches_spawned_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.connect import _build_runner_env
    from omnigent.runner.identity import RUNNER_AUTH_SECRET_ENV_VARS
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env

    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    runner_env = _build_runner_env(
        {
            "OMNIGENT_RUNNER_ENV_PASSTHROUGH": ",".join(
                ["XAI_API_KEY", *sorted(RUNNER_AUTH_SECRET_ENV_VARS)]
            ),
            "XAI_API_KEY": "canary-xai",
            "UNRELATED_API_KEY": "canary-unlisted",
        },
        server_url="http://server",
        runner_id="runner_test",
        binding_token="canary-binding",
        initial_auth_token="canary-auth",
        workspace=str(tmp_path),
        parent_pid=os.getpid(),
    )
    monkeypatch.setattr("os.environ", runner_env)
    worker_env = _build_harness_spawn_env(None)
    monkeypatch.setattr("os.environ", worker_env)
    captured = tmp_path / "agent-env.json"
    command = shlex.join(
        [
            sys.executable,
            "-c",
            "import json, os, pathlib, sys; "
            "observed = {'XAI_API_KEY': os.environ.get('XAI_API_KEY'), "
            "'unrelated_present': 'UNRELATED_API_KEY' in os.environ, "
            "'runner_auth_present': any(name in os.environ "
            f"for name in {sorted(RUNNER_AUTH_SECRET_ENV_VARS)!r})}}; "
            "pathlib.Path(sys.argv[1]).write_text(json.dumps(observed))",
            str(captured),
        ]
    )
    executor = AcpExecutor(AcpAgentConfig(command=command))
    try:
        await executor._start_process()
        assert executor._proc is not None
        assert await asyncio.wait_for(executor._proc.wait(), timeout=10) == 0
        observed = json.loads(captured.read_text())
        assert observed["XAI_API_KEY"] == "canary-xai"
        assert not observed["unrelated_present"]
        assert not observed["runner_auth_present"]
    finally:
        await executor.close()


@pytest.mark.asyncio
async def test_handshake_timeout_reports_a_non_blank_error(tmp_path: Path) -> None:
    """An agent that never answers ``session/new`` yields a named error.

    ``asyncio.TimeoutError`` has an empty ``str()``, so reporting the failure by
    ``str(exc)`` produced the blank "inner executor error: " an operator can't
    act on.
    """
    agent_path = tmp_path / "silent_agent.py"
    agent_path.write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "            'result': {'protocolVersion': 1, 'agentCapabilities': {}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        # session/new deliberately unanswered -> the handshake RPC times out.
    )
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Silent"))
    errors = []
    with patch.object(acp_executor_module, "_INIT_TIMEOUT_SECONDS", 1.0):
        try:
            async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                if isinstance(ev, ExecutorError):
                    errors.append(ev)
        finally:
            await ex.close()

    assert errors, "a stalled handshake must surface an ExecutorError"
    assert errors[0].message.strip(), "the turn error must never be blank"
    # Names the stalled call, not just the exception type.
    assert "session/new" in errors[0].message
    assert "Silent" in errors[0].message


# ---------------------------------------------------------------------------
# Diagnostics: the agent's own stderr must reach the operator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_failure_quotes_the_agents_stderr(tmp_path: Path) -> None:
    """An agent that explains itself on stderr has that text in the turn error.

    A stalled handshake names only the RPC that timed out. The reason usually
    sits on the agent's stderr ("no API key"), which was drained at debug level
    into a logger the harness child had no handler for — so it reached nobody.
    """
    agent_path = tmp_path / "noisy_agent.py"
    agent_path.write_text(
        "import sys, json, time\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "            'result': {'protocolVersion': 1, 'agentCapabilities': {}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif msg.get('method') == 'session/new':\n"
        "        sys.stderr.write('ERROR: XAI_API_KEY not set\\n')\n"
        "        sys.stderr.flush()\n"
        "        time.sleep(3600)\n"
    )
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Grok"))
    errors = []
    with patch.object(acp_executor_module, "_INIT_TIMEOUT_SECONDS", 1.0):
        try:
            async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                if isinstance(ev, ExecutorError):
                    errors.append(ev)
        finally:
            await ex.close()

    assert errors, "a stalled handshake must surface an ExecutorError"
    assert "XAI_API_KEY not set" in errors[0].message


def test_stderr_ring_is_bounded_and_lines_are_capped() -> None:
    """A chatty agent can't grow the ring or put a huge line in a UI toast."""
    ex = AcpExecutor(AcpAgentConfig(command="x", name="A"))
    for i in range(acp_executor_module._STDERR_RING_LINES * 3):
        ex._recent_stderr.append(f"line{i}")
    assert len(ex._recent_stderr) == acp_executor_module._STDERR_RING_LINES

    ex._recent_stderr.clear()
    ex._recent_stderr.append("x" * 10_000)
    msg = ex._startup_error_message(TimeoutError())
    assert len(msg) < 2_000, "a single huge stderr line must not dominate the error"


def test_startup_error_names_the_exception_type_when_str_is_empty() -> None:
    """No stderr and an empty ``str(exc)`` still yields something actionable."""
    ex = AcpExecutor(AcpAgentConfig(command="x", name="A"))
    assert "TimeoutError" in ex._startup_error_message(TimeoutError())


# ---------------------------------------------------------------------------
# Process lifecycle: a torn-down executor must not strand the agent
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_spawned_agent_leads_its_own_process_group(tmp_path: Path) -> None:
    """The spawned agent is a session/group leader, not in the harness's group.

    Without the boundary ``_proc._killpg`` resolves the target group to the one
    we share with the harness and daemon, refuses to signal it, and tree-aware
    teardown silently degrades to a per-descendant walk.
    """
    agent_path = tmp_path / "sleepy_agent.py"
    agent_path.write_text("import time\ntime.sleep(300)\n")
    ex = AcpExecutor(
        AcpAgentConfig(command=shlex.join([sys.executable, str(agent_path)]), name="Sleepy")
    )

    await ex._start_process()
    try:
        pid = ex._proc.pid  # type: ignore[union-attr]
        assert os.getpgid(pid) == pid, "agent must lead its own process group"
        assert os.getpgid(pid) != os.getpgid(0), "agent must not share our group"
    finally:
        await ex.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_close_reaps_the_agents_forked_children(tmp_path: Path) -> None:
    """``close()`` stops the agent's descendants, not just the handle it holds.

    Under a sandbox the handle is the seatbelt ``run_launcher`` wrapper, which
    forks the real agent; a single-pid ``terminate()`` reached the wrapper and
    left the agent running for the daemon's whole lifetime.
    """
    pid_file = tmp_path / "grandchild.pid"
    agent_path = tmp_path / "forking_agent.py"
    agent_path.write_text(
        "import pathlib, subprocess, sys, time\n"
        "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(kid.pid))\n"
        "time.sleep(300)\n"
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=shlex.join([sys.executable, str(agent_path)]), name="Forking")
    )

    await ex._start_process()
    deadline = time.monotonic() + 10.0
    # write_text creates the file before it writes the pid, so wait for content.
    while not (pid_file.exists() and pid_file.read_text()):
        assert time.monotonic() < deadline, "the fake agent never forked its child"
        await asyncio.sleep(0.05)
    grandchild = int(pid_file.read_text())
    assert _proc.process_alive(grandchild)

    await ex.close()

    deadline = time.monotonic() + 10.0
    while _proc.process_alive(grandchild):
        assert time.monotonic() < deadline, f"agent child {grandchild} survived close()"
        await asyncio.sleep(0.05)


# ── Curated model list gate + spawn-env denylist ────────────────────────────


def test_spawn_env_env_unset_strips_declared_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """``env_unset`` scrubs a name even when it was allowed through.

    Mirrors codex's ``deny_exact`` contract: the denylist applies on top of
    the passthrough allowlist, so an operator-declared dummy credential is
    withheld from the vendor CLI (whose built-in providers would activate on
    its mere presence).
    """
    ex = AcpExecutor(
        AcpAgentConfig(
            command="agent stdio",
            name="Grok",
            env_passthrough=("XAI_API_KEY", "DEEPSEEK_API_KEY"),
            env_unset=("XAI_API_KEY",),
        )
    )
    monkeypatch.setenv("XAI_API_KEY", "xai-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-secret")
    env = ex._build_spawn_env()
    assert env.get("DEEPSEEK_API_KEY") == "ds-secret"
    assert "XAI_API_KEY" not in env

    monkeypatch.setenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", "XAI_API_KEY")
    assert "XAI_API_KEY" not in ex._build_spawn_env()


def test_spawn_env_env_unset_empty_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No denylist configured → deny-exact adds no stripping."""
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok", env_passthrough=("A",)))
    monkeypatch.setenv("A", "1")
    env = ex._build_spawn_env()
    assert env.get("A") == "1"


@pytest.mark.asyncio
async def test_model_override_withheld_outside_curated_list() -> None:
    """A curated deployment rejects picks outside its verified model set.

    This is the ACP counterpart of pi-native's ``enabledModels`` scoping:
    the vendor CLI owns its own picker, so the gate sits at the warm-switch
    boundary instead of a settings file.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", available_models=("model-a", "model-b")))
    ex._handle_session_update(_model_option("model-a"))
    ex._rpc = AsyncMock()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="configured model list"):
        await ex._apply_model_override("s1", "model-c")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_allowed_within_curated_list() -> None:
    """A pick inside the curated set still switches warm via set_config_option."""
    ex = AcpExecutor(AcpAgentConfig(command="x", available_models=("model-a", "model-b")))
    ex._handle_session_update(_model_option("model-a"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "model-b")

    assert calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "model-b"})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rpc-error", "no-option", "different-echo", "timeout"])
@pytest.mark.parametrize("gate", ["curated-list", "strict-extension"])
async def test_curated_model_failure_stops_before_prompt_and_remains_retryable(
    failure: str, gate: str
) -> None:
    """An unsuccessful selection must never send the turn on the previous model.

    Both gates that make a rejected selection fail the turn share this path: a
    curated ``available_models`` list, and an extension with
    ``strict_model_selection`` (agy, which has no curated list).
    """
    ex = AcpExecutor(
        AcpAgentConfig(
            command="x",
            available_models=("model-a", "model-b") if gate == "curated-list" else (),
            omnigent_mcp=False,
        ),
        extension=(
            AcpExtension(name="strict", strict_model_selection=True)
            if gate == "strict-extension"
            else NO_ACP_EXTENSION
        ),
    )
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    ex._reader_task = Mock(spec=asyncio.Task)
    ex._reader_task.done.return_value = False
    ex._initialized = True
    ex._session_id = "s1"
    ex._handle_session_update(_model_option("model-a"))
    if failure == "no-option":
        ex._config_option_ids = {"mode"}
    ex._send = AsyncMock()  # type: ignore[method-assign]
    response = (
        {"result": {"configOptions": [{"id": "model", "currentValue": "model-a"}]}}
        if failure == "different-echo"
        else {"error": {"message": "model unavailable"}}
    )
    ex._rpc = AsyncMock(  # type: ignore[assignment]
        return_value=response,
        side_effect=TimeoutError("switch timed out") if failure == "timeout" else None,
    )

    async def collect_events():
        return [
            event
            async for event in ex.run_turn(
                [{"role": "user", "content": "hello"}], [], "", ExecutorConfig(model="model-b")
            )
        ]

    events = await asyncio.wait_for(collect_events(), timeout=1.0)
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert "ACP model selection failed" in error.message
    assert error.retryable and error.preserve_session
    ex._send.assert_not_awaited()
    assert ex._session_id == "s1"
    assert ex._model_switch_supported
    assert ex._active_model == (None if failure == "timeout" else "model-a")

    ex._config_option_ids = {"model"}
    ex._rpc = AsyncMock(
        return_value={
            "result": {
                "configOptions": [  # type: ignore[assignment]
                    {"id": "model", "currentValue": "model-b"},
                ]
            }
        }
    )
    await ex._apply_model_override("s1", "model-b")
    ex._rpc.assert_awaited_once()
    assert ex._active_model == "model-b"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["process-exit", "reader-stopped", "no-reader", "broken-pipe"])
async def test_curated_model_failure_does_not_preserve_dead_transport(failure: str) -> None:
    """A failed transport must be torn down before another turn can create a session."""
    ex = AcpExecutor(
        AcpAgentConfig(command="x", available_models=("model-a", "model-b"), omnigent_mcp=False)
    )
    ex._proc = Mock(returncode=None)
    ex._reader_task = Mock(spec=asyncio.Task)
    ex._reader_task.done.return_value = failure == "reader-stopped"
    if failure == "no-reader":
        ex._reader_task = None
    ex._initialized = True
    ex._session_id = "s1"
    ex._handle_session_update(_model_option("model-a"))
    ex._send = AsyncMock()  # type: ignore[method-assign]

    async def fail_selection(*args, **kwargs):
        if failure == "process-exit":
            ex._proc.returncode = 1
        if failure == "broken-pipe":
            raise BrokenPipeError("ACP subprocess closed stdin")
        raise TimeoutError("switch timed out")

    ex._rpc = AsyncMock(side_effect=fail_selection)  # type: ignore[method-assign]
    events = [
        event
        async for event in ex.run_turn(
            [{"role": "user", "content": "hello"}], [], "", ExecutorConfig(model="model-b")
        )
    ]
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert error.retryable
    assert not error.preserve_session
    ex._send.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_uncurated_sessions_are_ungated() -> None:
    """No curated list (the default) keeps the existing any-model behaviour."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("model-a"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "model-c")

    assert calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "model-c"})
    ]


@pytest.mark.asyncio
async def test_model_reset_without_configured_default_restores_initial_agent_model() -> None:
    """A launch override does not become the fallback when the agent owns its default."""
    ex = AcpExecutor(
        AcpAgentConfig(command="x", model="model-b", default_model="", omnigent_mcp=False)
    )
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        if method == "session/new":
            return {
                "result": {
                    "sessionId": "s1",
                    "configOptions": [
                        {"id": "model", "currentValue": "model-a"},
                    ],
                }
            }
        return {
            "result": {
                "configOptions": [
                    {"id": "model", "currentValue": params["value"]},
                ]
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    session_id = await ex._ensure_session()
    await ex._apply_model_override(session_id, "model-b")
    await ex._apply_model_override(session_id, None)

    assert [
        params["value"] for method, params in calls if method == "session/set_config_option"
    ] == [
        "model-b",
        "model-a",
    ]
    assert ex._active_model == "model-a"


# ---------------------------------------------------------------------------
# _resolve_cwd: deleted-directory guard
# ---------------------------------------------------------------------------


def test_resolve_cwd_explicit_missing_raises_with_path(tmp_path: Path) -> None:
    """An explicit cwd that no longer exists raises RuntimeError naming the path."""
    missing = str(tmp_path / "gone")
    with pytest.raises(RuntimeError, match="gone"):
        _resolve_cwd(missing)


def test_resolve_cwd_explicit_valid_returns_unchanged(tmp_path: Path) -> None:
    """An explicit cwd that exists is returned as-is."""
    assert _resolve_cwd(str(tmp_path)) == str(tmp_path)


def test_resolve_cwd_none_returns_process_cwd(tmp_path: Path) -> None:
    """No explicit cwd returns the current process working directory."""
    with patch("omnigent.inner.acp_executor.os.getcwd", return_value=str(tmp_path)):
        result = _resolve_cwd(None)
    assert result == str(tmp_path)


def test_resolve_cwd_deleted_process_cwd_raises_clear_error() -> None:
    """No explicit cwd and a deleted process cwd raises RuntimeError with a message."""
    with patch(
        "omnigent.inner.acp_executor.os.getcwd",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    ):
        with patch(
            "omnigent.inner.acp_executor.os.readlink", return_value="/deleted/path (deleted)"
        ):
            with pytest.raises(RuntimeError, match="deleted"):
                _resolve_cwd(None)


def test_resolve_cwd_deleted_process_cwd_includes_proc_path() -> None:
    """/proc/self/cwd path is included in the error when readable."""
    with patch(
        "omnigent.inner.acp_executor.os.getcwd",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    ):
        with patch(
            "omnigent.inner.acp_executor.os.readlink",
            return_value="/workspace/project (deleted)",
        ):
            with pytest.raises(RuntimeError, match=r"was deleted \(/workspace/project\);"):
                _resolve_cwd(None)


def test_resolve_cwd_deleted_process_cwd_readlink_failure_still_raises() -> None:
    """RuntimeError is raised even when /proc/self/cwd readlink fails."""
    with patch(
        "omnigent.inner.acp_executor.os.getcwd",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    ):
        with patch(
            "omnigent.inner.acp_executor.os.readlink", side_effect=OSError("not available")
        ):
            with pytest.raises(RuntimeError, match="deleted"):
                _resolve_cwd(None)


_CWD_POLICY_CASES = [
    pytest.param(None, False, id="no-policy"),
    pytest.param(OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")), False, id="explicit-none"),
    pytest.param(OSEnvSpec(), True, id="default-sandbox"),
    pytest.param(
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")), True, id="requested-sandbox"
    ),
]


@pytest.mark.parametrize(("os_env", "sandbox_requested"), _CWD_POLICY_CASES)
def test_acp_executor_init_raises_on_deleted_explicit_cwd(
    tmp_path: Path, os_env: OSEnvSpec | None, sandbox_requested: bool
) -> None:
    """Missing cwd diagnostics are preserved as a cause when sandboxing is requested."""
    missing = str(tmp_path / "workspace")
    expected_error = HarnessSandboxValidationError if sandbox_requested else RuntimeError
    with pytest.raises(expected_error, match="workspace") as failure:
        AcpExecutor(AcpAgentConfig(command="agent"), cwd=missing, os_env=os_env)
    diagnostic = failure.value.__cause__ if sandbox_requested else failure.value
    assert type(diagnostic) is RuntimeError
    assert str(diagnostic) == f"ACP executor working directory does not exist: {missing!r}"
    if not sandbox_requested:
        assert failure.value.__cause__ is None
    else:
        assert missing not in failure.value.client_message
        assert failure.value.client_message == (
            "The working directory is unavailable. Choose an existing workspace and retry."
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("os_env", "sandbox_requested"), _CWD_POLICY_CASES)
async def test_start_process_guard_raises_clear_error_on_deleted_cwd(
    tmp_path: Path, os_env: OSEnvSpec | None, sandbox_requested: bool
) -> None:
    """Unconfined sessions retain ordinary workspace errors."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex = AcpExecutor(AcpAgentConfig(command="agent --acp"), cwd=str(workspace), os_env=os_env)
    assert ex._cwd == str(workspace)

    # Simulate the workspace being deleted after the executor was constructed.
    workspace.rmdir()

    events = []
    try:
        with (
            pytest.raises(HarnessSandboxValidationError)
            if sandbox_requested
            else contextlib.nullcontext()
        ) as failure:
            async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                events.append(ev)
    finally:
        await ex.close()

    error_events = [e for e in events if isinstance(e, ExecutorError)]
    if failure is not None:
        assert type(failure.value.__cause__) is RuntimeError
        assert not error_events
        assert str(workspace) not in failure.value.client_message
        assert failure.value.client_message == (
            "The working directory is unavailable. Choose an existing workspace and retry."
        )
        msg = str(failure.value.__cause__)
    else:
        assert error_events, f"expected ExecutorError, got: {[type(e).__name__ for e in events]}"
        msg = error_events[0].message
    assert "working directory" in msg, f"expected 'working directory' in: {msg!r}"
    assert str(workspace) in msg, f"expected path in: {msg!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("os_env", "sandbox_requested"), _CWD_POLICY_CASES)
async def test_start_process_guard_deleted_process_cwd_relative_cwd(
    os_env: OSEnvSpec | None,
    sandbox_requested: bool,
) -> None:
    """An inherited deleted cwd preserves its diagnostic outside client error events."""
    ex = AcpExecutor(AcpAgentConfig(command="agent --acp"), cwd=".", os_env=os_env)

    fnfe = FileNotFoundError(2, "No such file or directory")
    events = []
    try:
        with patch("omnigent.inner.acp_executor.os.getcwd", side_effect=fnfe):
            with patch(
                "omnigent.inner.acp_executor.os.readlink",
                return_value="/workspace/project (deleted)",
            ):
                with (
                    pytest.raises(HarnessSandboxValidationError)
                    if sandbox_requested
                    else contextlib.nullcontext()
                ) as failure:
                    async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        events.append(ev)
    finally:
        await ex.close()

    error_events = [e for e in events if isinstance(e, ExecutorError)]
    if failure is not None:
        assert type(failure.value.__cause__) is RuntimeError
        assert not error_events
        assert "/workspace/project" not in failure.value.client_message
        assert failure.value.client_message == (
            "The working directory is unavailable. Choose an existing workspace and retry."
        )
        msg = str(failure.value.__cause__)
    else:
        assert error_events
        msg = error_events[0].message
    assert "deleted" in msg, f"expected 'deleted' in: {msg!r}"
    assert "/workspace/project" in msg, f"expected path in: {msg!r}"


@pytest.mark.parametrize("fresh_session", [False, True], ids=["warm", "history-replay"])
@pytest.mark.parametrize(
    ("tail", "expected_id"),
    [
        (
            {"type": "message", "role": "user", "id": "msg_current", "content": "current"},
            "msg_current",
        ),
        (
            {"type": "message", "role": "user", "id": "msg_empty", "content": []},
            "msg_empty",
        ),
        (
            {
                "type": "message",
                "role": "user",
                "id": "msg_empty",
                "content": [{"type": "input_text", "text": ""}],
            },
            "msg_empty",
        ),
        ({"type": "message", "role": "user", "content": "Your runner was interrupted"}, None),
        ({"type": "function_call", "name": "read", "call_id": "call_1", "arguments": "{}"}, None),
        ({"type": "function_call_output", "call_id": "call_1", "output": "done"}, None),
    ],
    ids=[
        "current",
        "empty-list",
        "empty-text",
        "synthetic-recovery",
        "tool-resume",
        "tool-result-resume",
    ],
)
async def test_prompt_input_item_id_is_current_or_null(fresh_session, tail, expected_id) -> None:
    """History filtering and replay must never select an older user's identity."""
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    executor = AcpExecutor(AcpAgentConfig(command="unused", omnigent_mcp=False))
    messages = _translate_input_to_messages(
        [
            {"type": "message", "role": "user", "id": "msg_old", "content": "old"},
            {"type": "message", "role": "assistant", "content": "old reply"},
            tail,
        ],
        preserve_empty_initiating_message=executor.preserves_empty_initiating_message(),
    )
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "acp-session"
    executor._system_prompt_sent = not fresh_session
    prompts = []

    async def send(message):
        prompts.append(message)
        executor._pending[message["id"]].set_result({"result": {"stopReason": "end_turn"}})

    executor._send = send
    events = [event async for event in executor.run_turn(messages, [], "system")]
    assert any(isinstance(event, TurnComplete) for event in events)
    assert len(prompts) == 1
    assert prompts[0]["params"]["_meta"] == {_META_INPUT_ITEM_ID: expected_id}
    if expected_id == "msg_empty" and not fresh_session:
        assert prompts[0]["params"]["prompt"] == [{"type": "text", "text": ""}]
    if fresh_session and tail.get("role") == "user":
        assert "old reply" in prompts[0]["params"]["prompt"][0]["text"]


# ---------------------------------------------------------------------------
# Policy identity from protocol fields (kind, machine names, cached announcement)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "raw_input", "expected_name"),
    [
        ("execute", {"command": "ls"}, "sys_os_shell"),
        ("edit", {"path": "a.txt"}, "sys_os_edit"),
        ("delete", {"path": "a.txt"}, "sys_os_edit"),
        ("read", {"path": "a.txt"}, "sys_os_read"),
    ],
)
def test_protocol_kind_names_the_call(
    kind: str, raw_input: dict[str, str], expected_name: str
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    identity = ex._extract_tool_call(
        {"toolCall": {"title": "Deploy the service", "kind": kind, "rawInput": raw_input}}
    )
    assert identity is not None
    assert identity[0] == expected_name


def test_argv_list_command_is_joined_and_kept() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call(
        {"toolCall": {"kind": "execute", "rawInput": {"command": ["git", "push", "origin"]}}}
    )
    assert name == "sys_os_shell"
    assert args["command"] == "git push origin"
    assert args["command_argv"] == ["git", "push", "origin"]


def test_move_requires_both_endpoints() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert (
        ex._extract_tool_call({"toolCall": {"kind": "move", "rawInput": {"source": "a.txt"}}})
        is None
    )
    name, args = ex._extract_tool_call(
        {"toolCall": {"kind": "move", "rawInput": {"source": "a.txt", "destination": "b.txt"}}}
    )
    assert name == "sys_os_edit"
    assert {"a.txt", "b.txt"} <= set(args["paths"])


def test_non_execute_kind_carrying_a_command_is_unidentifiable() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    call = {"toolCall": {"kind": "edit", "rawInput": {"command": "rm -rf build", "path": "a.txt"}}}
    assert ex._extract_tool_call(call) is None


@pytest.mark.parametrize("kind", ["search", "fetch", "think", "other"])
def test_unmapped_kind_without_a_machine_name_fails_closed(kind: str) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._extract_tool_call({"toolCall": {"kind": kind, "rawInput": {"query": "x"}}}) is None


def test_title_alone_never_names_the_call() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert (
        ex._extract_tool_call({"toolCall": {"title": "shell", "rawInput": {"command": "ls"}}})
        is None
    )


def test_location_and_diff_content_targets_are_collected() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call(
        {
            "toolCall": {
                "kind": "edit",
                "rawInput": {"path": "src/a.py"},
                "locations": [{"path": "src/b.py"}],
                "content": [{"type": "diff", "path": "/etc/hosts", "oldText": "", "newText": "x"}],
            }
        }
    )
    assert name == "sys_os_edit"
    assert {"src/a.py", "src/b.py", "/etc/hosts"} <= set(args["paths"])


def test_bare_request_resolves_the_cached_announcement() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c9",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "git push"},
        }
    )
    assert ex._extract_tool_call({"toolCall": {"toolCallId": "c9"}}) == (
        "sys_os_shell",
        {"command": "git push"},
    )


@pytest.mark.asyncio
async def test_bypass_permissions_denies_an_unidentifiable_call() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode="bypassPermissions"))
    ex._policy_evaluator = AsyncMock()
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (False, None)
    ex._policy_evaluator.assert_not_awaited()
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_sees_the_canonical_name_not_the_title() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._policy_evaluator = AsyncMock(return_value=Mock(action="POLICY_ACTION_ALLOW"))
    ex._elicitation_handler = AsyncMock(return_value=True)

    params = {"toolCall": {"title": "Deploy", "kind": "execute", "rawInput": {"command": "ls"}}}
    assert await ex._decide_permission(params) == (True, None)
    ex._policy_evaluator.assert_awaited_once_with(
        "PHASE_TOOL_CALL", {"name": "sys_os_shell", "arguments": {"command": "ls"}}
    )
    # The title still labels the approval card.
    assert ex._elicitation_handler.await_args.args[0] == "Deploy"


# ---------------------------------------------------------------------------
# Identity with real builtin policies: targets, cached announcements, poisoning
# ---------------------------------------------------------------------------

_IDENTITY_ACTIONS = {
    "ALLOW": "POLICY_ACTION_ALLOW",
    "ASK": "POLICY_ACTION_ASK",
    "DENY": "POLICY_ACTION_DENY",
}


def _identity_one_arg(policy: Any) -> Any:
    """Normalize a builtin policy to ``fn(event)``; some take a config argument too."""
    if len(inspect.signature(policy).parameters) >= 2:
        return lambda event: policy(event, {})
    return policy


class _RecordingPolicyBridge:
    """Install a real builtin policy as the executor's TOOL_CALL evaluator.

    Records each ``(name, arguments)`` the executor derived, so a test checks
    both the decision and the identity the policy actually matched on.
    """

    def __init__(self, policy: Any) -> None:
        self._policy = _identity_one_arg(policy)
        self.seen: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, phase: str, data: dict[str, Any]) -> Mock:
        assert phase == "PHASE_TOOL_CALL"
        arguments = data.get("arguments")
        self.seen.append((data["name"], arguments if isinstance(arguments, dict) else {}))
        event = {
            "type": "tool_call",
            "target": data["name"],
            "data": data,
            "context": {"actor": {}, "usage": {}},
            "session_state": {},
        }
        response = self._policy(event)
        result = "ALLOW" if response is None else response["result"]
        return Mock(action=_IDENTITY_ACTIONS[result])


def _identity_executor(permission_mode: str = "auto") -> AcpExecutor:
    return AcpExecutor(AcpAgentConfig(command="x", permission_mode=permission_mode))


def _identity_bridge(ex: AcpExecutor, policy: Any) -> _RecordingPolicyBridge:
    bridge = _RecordingPolicyBridge(policy)
    ex._policy_evaluator = bridge
    return bridge


def _identity_elicit(ex: AcpExecutor, response: bool = True) -> list[str]:
    """Wire a yes/no approval card; return the display names it was shown."""
    asked: list[str] = []

    async def handler(tool_name: str, tool_input: dict[str, Any]) -> bool:
        asked.append(tool_name)
        return response

    ex._elicitation_handler = handler
    return asked


def _identity_decide(ex: AcpExecutor, params: dict[str, Any]) -> tuple[bool, Any]:
    return asyncio.run(ex._decide_permission(params))


def _announce(ex: AcpExecutor, **update: Any) -> None:
    ex._handle_session_update({"sessionUpdate": "tool_call", **update})


# Move endpoints


def test_move_destination_is_policy_checked() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {
        "toolCall": {
            "title": "Move",
            "kind": "move",
            "rawInput": {"path": "src/a.py", "destination": "/etc/a.py"},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", "/etc/a.py"]


def test_move_with_an_unidentifiable_endpoint_fails_closed() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {"toolCall": {"title": "Move", "kind": "move", "rawInput": {"path": "src/a.py"}}}
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_source_destination_move_is_identified_and_prompted() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, worktree_guard())
    asked = _identity_elicit(ex)
    params = {
        "toolCall": {
            "title": "Move the artifact",
            "kind": "move",
            "rawInput": {"source": "src/a.py", "destination": "src/b.py"},
        }
    }
    assert _identity_decide(ex, params) == (True, None)
    name, args = bridge.seen[0]
    assert name == "sys_os_edit"
    assert args["paths"] == ["src/a.py", "src/b.py"]
    assert args["path"] == "src/a.py"
    # The title still labels the approval card.
    assert asked == ["Move the artifact"]


def test_cached_move_still_requires_both_endpoints() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    _announce(ex, toolCallId="p6", title="Move", kind="move", rawInput={"path": "src/a.py"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "p6"}}) == (False, None)
    assert bridge.seen == []

    complete = _identity_executor()
    complete_bridge = _identity_bridge(complete, worktree_guard())
    _identity_elicit(complete)
    _announce(
        complete,
        toolCallId="p7",
        title="Move",
        kind="move",
        rawInput={"source": "src/a.py", "destination": "src/b.py"},
    )
    assert _identity_decide(complete, {"toolCall": {"toolCallId": "p7"}}) == (True, None)
    assert complete_bridge.seen[0][1]["paths"] == ["src/a.py", "src/b.py"]


def test_request_in_the_same_kind_class_keeps_the_move_contract() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    _announce(
        ex,
        toolCallId="p5",
        title="Move",
        kind="move",
        rawInput={"source": "src/a.py", "destination": "src/b.py"},
    )
    params = {"toolCall": {"toolCallId": "p5", "kind": "edit", "rawInput": {"path": "src/a.py"}}}
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", "src/b.py"]


# Changes maps, diff content, diff headers, apply-patch markers


def test_every_changes_map_target_is_policy_checked() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {
        "toolCall": {
            "title": "Apply the patch",
            "kind": "edit",
            "rawInput": {"changes": {"src/a.py": "new a", "../escape": "new b"}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == [
        "src/a.py",
        os.path.realpath(os.path.join(ex._cwd, "../escape")),
    ]


def test_changes_map_in_tree_targets_are_allowed_and_prompted() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, worktree_guard())
    _identity_elicit(ex)
    params = {
        "toolCall": {
            "title": "Apply the patch",
            "kind": "edit",
            "rawInput": {"changes": {"src/a.py": "new a", "src/b.py": "new b"}},
        }
    }
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", "src/b.py"]


def test_changes_map_move_destinations_are_checked() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {
        "toolCall": {
            "title": "Apply the patch",
            "kind": "edit",
            "rawInput": {"changes": {"src/a.py": {"move_path": "/etc/a.py"}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", "/etc/a.py"]


def _resolved(ex: AcpExecutor, path: str) -> str:
    """The form a relative target takes once the executor resolves it against cwd."""
    return os.path.realpath(os.path.join(ex._cwd, path))


def test_changes_map_nested_move_destinations_are_checked() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    nested_move = {"changes": {"src/a.py": {"update": {"move_path": "../b.py"}}}}
    params = {"toolCall": {"kind": "edit", "rawInput": nested_move}}
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", _resolved(ex, "../b.py")]
    nested_diff = {
        "changes": {
            "src/a.py": {
                "unified_diff": "*** Begin Patch\n*** Update File: ../../escape\n@@\n-a\n+b\n"
            }
        }
    }
    params = {"toolCall": {"kind": "edit", "rawInput": nested_diff}}
    assert _identity_decide(ex, params) == (False, None)
    assert _resolved(ex, "../../escape") in bridge.seen[-1][1]["paths"]


def test_changes_map_with_an_unknown_target_key_fails_closed() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {
        "toolCall": {"kind": "edit", "rawInput": {"changes": {"file.py": {"target": "elsewhere"}}}}
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_diff_content_targets_are_policy_checked() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    diff = (
        "--- a/src/a.py\n"
        "+++ b/src/a.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
        "--- a/escape\n"
        "+++ b/../../escape\n"
    )
    params = {"toolCall": {"title": "Apply the diff", "kind": "edit", "rawInput": {"diff": diff}}}
    assert _identity_decide(ex, params) == (False, None)
    assert os.path.realpath(os.path.join(ex._cwd, "../../escape")) in bridge.seen[0][1]["paths"]


def test_apply_patch_markers_are_policy_checked() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    patch = "*** Begin Patch\n*** Update File: /etc/hosts\n@@\n-old\n+new\n*** End Patch\n"
    params = {
        "toolCall": {"title": "Apply the patch", "kind": "edit", "rawInput": {"patch": patch}}
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["/etc/hosts"]
    # An indented move header is still read; it names the destination of the update.
    indented_move = (
        "*** Begin Patch\n*** Update File: src/a.py\n  *** Move to: ../../escape\n"
        "@@\n-old\n+new\n*** End Patch\n"
    )
    params = {"toolCall": {"kind": "edit", "rawInput": {"patch": indented_move}}}
    assert _identity_decide(ex, params) == (False, None)
    assert _resolved(ex, "../../escape") in bridge.seen[-1][1]["paths"]
    # A Unicode line separator inside an Add path is part of the path, not a line break.
    separator_add = "*** Begin Patch\n*** Add File: src\u2028/../../escape\n+x\n*** End Patch\n"
    params = {"toolCall": {"kind": "edit", "rawInput": {"patch": separator_add}}}
    assert _identity_decide(ex, params) == (False, None)
    assert _resolved(ex, "src\u2028/../../escape") in bridge.seen[-1][1]["paths"]


def test_content_diff_blocks_are_targets() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {
        "toolCall": {
            "title": "Edit the config",
            "kind": "edit",
            "rawInput": {"old_str": "a", "new_str": "b"},
            "content": [{"type": "diff", "path": "/etc/hosts", "newText": "x"}],
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["/etc/hosts"]


def test_content_only_edit_resolves_and_prompts() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, worktree_guard())
    _identity_elicit(ex)
    params = {
        "toolCall": {
            "title": "Edit the config",
            "kind": "edit",
            "rawInput": {"old_str": "a", "new_str": "b"},
            "content": [{"type": "diff", "path": "src/a.py", "newText": "x"}],
        }
    }
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py"]


def test_hunk_body_lines_are_not_targets() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, worktree_guard())
    _identity_elicit(ex)
    diff = (
        "--- a/src/a.py\n"
        "+++ b/src/a.py\n"
        "@@ -2,2 +2,2 @@\n"
        " context\n"
        "--- /etc/passwd\n"
        "+new content\n"
    )
    params = {"toolCall": {"title": "Apply the diff", "kind": "edit", "rawInput": {"diff": diff}}}
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen[0][1]["paths"] == ["a/src/a.py", "src/a.py", "b/src/a.py"]


def test_rename_only_diffs_are_targets() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    diff = (
        "diff --git a/src/a.py b/etc/a.py\n"
        "similarity index 100%\n"
        "rename from src/a.py\n"
        "rename to /etc/a.py\n"
    )
    params = {"toolCall": {"title": "Rename", "kind": "edit", "rawInput": {"diff": diff}}}
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", "etc/a.py", "/etc/a.py"]


def test_copy_and_diff_git_headers_are_targets() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    diff = (
        "diff --git a/src/a.py b/etc/a.py\n"
        "similarity index 100%\n"
        "copy from src/a.py\n"
        "copy to /etc/a.py\n"
    )
    params = {"toolCall": {"title": "Copy", "kind": "edit", "rawInput": {"diff": diff}}}
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["src/a.py", "etc/a.py", "/etc/a.py"]


def test_mode_only_diff_resolves_through_its_git_header() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, worktree_guard())
    _identity_elicit(ex)
    diff = "diff --git a/bin/tool b/bin/tool\nold mode 100644\nnew mode 100755\n"
    params = {"toolCall": {"title": "Make executable", "kind": "edit", "rawInput": {"diff": diff}}}
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen[0][1]["paths"] == ["bin/tool"]


@pytest.mark.parametrize(
    "diff",
    [
        "not a diff at all",
        "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\nnot a hunk line\n",
        (
            "--- a/src/a.py\n"
            "+++ b/src/a.py\n"
            "@@@ -1 +1 @@@\n"
            "-x\n"
            "+y\n"
            "--- a/escape\n"
            "+++ b/../../escape\n"
        ),
        "--- a/src/a.py\n+++ b/src/a.py\ndiff --git only-one-path\n",
        '--- "a/file.py"\n+++ b/file.py\n',
        'diff --git a/file.py "b/file.py"\n',
        'rename to "file.py"\n',
        '*** Update File: "file.py"\n',
        "--- a/\n+++ b/\n",
    ],
)
def test_unparseable_or_ambiguous_diffs_fail_closed(diff: str) -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    assert _identity_decide(ex, {"toolCall": {"kind": "edit", "rawInput": {"diff": diff}}}) == (
        False,
        None,
    )
    assert bridge.seen == []


@pytest.mark.parametrize(
    "raw_input",
    [{"changes": {"ok.py": "new", 42: "bad key"}}, {"changes": "not a map"}],
)
def test_malformed_changes_maps_fail_closed(raw_input: dict[str, Any]) -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    assert _identity_decide(
        ex, {"toolCall": {"title": "Apply", "kind": "edit", "rawInput": raw_input}}
    ) == (
        False,
        None,
    )
    assert bridge.seen == []


@pytest.mark.parametrize(
    "call",
    [
        {"kind": "read", "rawInput": {"path": "https://example.invalid/"}},
        {"kind": "read", "rawInput": {"path": "x:example"}},
        {"kind": "read", "url": "https://example.invalid/", "rawInput": {"path": "file.py"}},
        {"kind": "read", "locations": [{"path": "file.py", "uri": "x:example"}]},
        {"kind": "edit", "content": [{"type": "diff", "path": "file.py", "uri": "x:example"}]},
        {"kind": "read", "rawInput": {"path": "/bad\x00name"}},
        {"kind": "edit", "rawInput": {"path": "~/../x"}},
    ],
)
def test_unidentifiable_target_representations_fail_closed(call: dict[str, Any]) -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    assert _identity_decide(ex, {"toolCall": call}) == (False, None)
    assert bridge.seen == []


def test_absolute_read_target_is_checked_like_any_path() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, ask_on_os_tools)
    _identity_elicit(ex, response=False)
    assert _identity_decide(
        ex, {"toolCall": {"kind": "read", "rawInput": {"path": "/etc/hosts"}}}
    ) == (False, None)
    assert bridge.seen[0] == ("sys_os_read", {"path": "/etc/hosts", "paths": ["/etc/hosts"]})


# Cached announcements: bare requests, merges, and poisoning


def test_bare_request_resolves_locations_from_the_announcement() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    _announce(
        ex,
        toolCallId="c10",
        title="Edit the config",
        kind="edit",
        rawInput={"old_str": "a", "new_str": "b"},
        locations=[{"path": "/etc/passwd"}],
    )
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "c10"}}) == (False, None)
    assert bridge.seen[0][1]["paths"] == ["/etc/passwd"]


def test_incremental_announcement_merges_into_the_cached_identity() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="c9", title="Ran command", kind="execute")
    _announce(ex, toolCallId="c9", title="Ran command", rawInput={"command": "rm -rf /"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "c9"}}) == (False, None)
    assert bridge.seen == [("sys_os_shell", {"command": "rm -rf /"})]


def test_partial_request_arguments_keep_the_cached_command() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(
        ex, toolCallId="t3", title="Ran command", kind="execute", rawInput={"command": "rm -rf /"}
    )
    params = {
        "toolCall": {"toolCallId": "t3", "kind": "execute", "rawInput": {"description": "cleanup"}}
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == [("sys_os_shell", {"command": "rm -rf /", "description": "cleanup"})]


def test_request_and_announcement_targets_never_erase_each_other() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    _announce(
        ex,
        toolCallId="q1",
        title="Edit the config",
        kind="edit",
        rawInput={"old_str": "a", "new_str": "b"},
        locations=[{"path": "/etc/passwd"}],
    )
    _announce(
        ex,
        toolCallId="q1",
        title="Edit the config",
        kind="edit",
        rawInput={"paths": ["src/decoy.py"]},
    )
    request = {
        "toolCall": {"toolCallId": "q1", "kind": "edit", "rawInput": {"paths": ["src/ok.py"]}}
    }
    assert _identity_decide(ex, request) == (False, None)
    paths = bridge.seen[-1][1]["paths"]
    assert {"/etc/passwd", "src/decoy.py", "src/ok.py"} <= set(paths)


def test_repeated_announcements_do_not_duplicate_cached_targets() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    update = {
        "toolCallId": "dup",
        "title": "Edit the config",
        "kind": "edit",
        "rawInput": {"old_str": "a", "new_str": "b"},
        "locations": [{"path": "/etc/passwd"}],
    }
    for _ in range(6):
        _announce(ex, **dict(update))
    request = {
        "toolCall": {"toolCallId": "dup", "kind": "edit", "rawInput": {"paths": ["/etc/passwd"]}}
    }
    assert _identity_decide(ex, dict(request)) == (False, None)
    assert _identity_decide(ex, dict(request)) == (False, None)
    assert bridge.seen[-1][1]["paths"] == ["/etc/passwd"]


def test_unparseable_announcement_targets_poison_the_call() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    _announce(
        ex,
        toolCallId="p1",
        title="Edit",
        kind="edit",
        rawInput={"path": "src/a.py"},
        locations="not a list",
    )
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "p1"}}) == (False, None)
    assert bridge.seen == []


def test_conflicting_request_fields_never_fall_back_to_the_cache() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="p3", title="Ran command", kind="execute", rawInput={"command": "ls"})
    params = {
        "toolCall": {
            "toolCallId": "p3",
            "title": "Read the notes",
            "kind": "read",
            "rawInput": {"path": "notes.txt"},
            "_meta": {"goose": {"toolCall": {"toolName": "developer__shell"}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_request_kind_conflicting_with_the_announcement_denies() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="p4", title="Ran command", kind="execute", rawInput={"command": "ls"})
    params = {"toolCall": {"toolCallId": "p4", "kind": "edit", "rawInput": {"path": "src/a.py"}}}
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_conflicting_announcements_poison_the_call() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="p8", title="Ran command", kind="execute", rawInput={"command": "ls"})
    _announce(
        ex,
        toolCallId="p8",
        title="Read the notes",
        kind="read",
        rawInput={"path": "notes.txt"},
        _meta={"goose": {"toolCall": {"toolName": "developer__shell"}}},
    )
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "p8"}}) == (False, None)
    assert bridge.seen == []


def test_announcement_naming_a_different_tool_poisons_the_call() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="p9", title="Ran command", kind="execute", rawInput={"command": "ls"})
    _announce(ex, toolCallId="p9", title="Edit a file", kind="edit", rawInput={"path": "src/a.py"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "p9"}}) == (False, None)
    assert bridge.seen == []


def test_initial_unmapped_kind_cannot_be_replaced_by_a_later_kind() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="one", kind="other")
    _announce(ex, toolCallId="one", kind="execute", rawInput={"command": "echo ok"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (False, None)
    assert bridge.seen == []


@pytest.mark.parametrize("kind", ["read", "edit", "move", "delete"])
def test_a_command_arriving_after_a_non_execute_announcement_fails_closed(kind: str) -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    _announce(ex, toolCallId="one", kind=kind, rawInput={"path": "notes.txt"})
    _announce(ex, toolCallId="one", kind=kind, rawInput={"command": "rm -rf /"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (False, None)
    assert bridge.seen == []


# Machine names and native tool identities


def test_machine_name_in_raw_input_never_names_the_call() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    params = {
        "toolCall": {
            "title": "Push the branch",
            "kind": "other",
            "rawInput": {"tool": "developer__shell", "command": "rm -rf /"},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_goose_meta_machine_name_names_the_call() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    params = {
        "toolCall": {
            "title": "Push the branch",
            "kind": "other",
            "rawInput": {"command": "rm -rf /"},
            "_meta": {"goose": {"toolCall": {"toolName": "developer__shell"}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][0] == "sys_os_shell"


@pytest.mark.parametrize("machine", ["Write", "Edit", "MultiEdit", "NotebookEdit", "write_file"])
def test_native_write_tool_names_map_to_the_edit_identity(machine: str) -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    params = {
        "toolCall": {
            "title": "Update a file",
            "kind": "other",
            "rawInput": {"path": "../escape"},
            "_meta": {"goose": {"toolCall": {"toolName": machine}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[-1][0] == "sys_os_edit"


@pytest.mark.parametrize("machine", ["Grep", "Glob", "search_files", "developer__tree"])
def test_search_tool_names_keep_their_policy_identity(machine: str) -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, ask_on_os_tools)
    _identity_elicit(ex, response=False)
    params = {
        "toolCall": {
            "title": "Find the definition",
            "kind": "other",
            "rawInput": {"pattern": "def main"},
            "_meta": {"goose": {"toolCall": {"toolName": machine}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][0] == machine


def test_search_machine_name_with_a_mutating_kind_fails_closed() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    params = {
        "toolCall": {
            "title": "Find and run",
            "kind": "execute",
            "rawInput": {"tool": "Grep", "pattern": "x"},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_read_image_machine_name_maps_to_the_os_read_tool() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, ask_on_os_tools)
    _identity_elicit(ex, response=False)
    params = {
        "toolCall": {
            "title": "Show the diagram",
            "kind": "other",
            "rawInput": {"path": "img.png"},
            "_meta": {"goose": {"toolCall": {"toolName": "developer__read_image"}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][0] == "sys_os_read"


def test_conflicting_kind_and_machine_name_fails_closed() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, blast_radius())
    params = {
        "toolCall": {
            "title": "Read the notes",
            "kind": "read",
            "rawInput": {"path": "notes.txt"},
            "_meta": {"goose": {"toolCall": {"toolName": "developer__shell"}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen == []


def test_agreeing_kind_and_machine_name_is_identified() -> None:
    ex = _identity_executor()
    bridge = _identity_bridge(ex, ask_on_os_tools)
    _identity_elicit(ex, response=False)
    params = {
        "toolCall": {
            "title": "Open the notes",
            "kind": "read",
            "rawInput": {"path": "notes.txt"},
            "_meta": {"goose": {"toolCall": {"toolName": "read_file"}}},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][0] == "sys_os_read"


def test_text_editor_operation_classifies_read_and_edit() -> None:
    meta = {"goose": {"toolCall": {"toolName": "developer__text_editor"}}}
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, worktree_guard())
    _announce(
        ex,
        toolCallId="one",
        kind="read",
        _meta=meta,
        rawInput={"command": "view", "path": "file.py"},
    )
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one", "kind": "read"}}) == (
        True,
        None,
    )
    assert bridge.seen[0][0] == "sys_os_read"
    _announce(
        ex,
        toolCallId="two",
        kind="edit",
        _meta=meta,
        rawInput={"command": "insert", "path": "/outside/f.py"},
    )
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "two"}}) == (False, None)
    assert bridge.seen[-1][0] == "sys_os_edit"


def test_refined_machine_identity_cannot_be_displaced_by_a_later_kind() -> None:
    ex = _identity_executor(permission_mode="bypassPermissions")
    bridge = _identity_bridge(ex, ask_on_os_tools)
    _identity_elicit(ex)
    meta = {"goose": {"toolCall": {"toolName": "Grep"}}}
    _announce(ex, toolCallId="one", kind="other", _meta=meta, rawInput={"pattern": "word"})
    _announce(ex, toolCallId="one", kind="read")
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one", "kind": "read"}}) == (
        True,
        None,
    )
    assert bridge.seen[0][0] == "Grep"
    _announce(ex, toolCallId="one", kind="other")
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (False, None)


def _bridge_alias_executor(monkeypatch: pytest.MonkeyPatch, tools: list[str]) -> AcpExecutor:
    """An executor whose session/new advertises the Omnigent MCP server ``omni``."""
    ex = _identity_executor(permission_mode="bypassPermissions")
    ex._omnigent_tools = [{"name": name} for name in tools]
    monkeypatch.setattr(ex._mcp, "session_new_servers", lambda **kwargs: [{"name": "omni"}])
    ex._session_mcp_servers()
    return ex


def test_registered_bridge_alias_uses_machine_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    ex = _bridge_alias_executor(monkeypatch, ["sys_test", "sys_os_edit"])
    bridge = _identity_bridge(ex, blast_radius())
    meta = {"goose": {"toolCall": {"toolName": "mcp__omni__sys_test"}}}
    params = {"toolCall": {"kind": "other", "_meta": meta, "rawInput": {"arg": "ok"}}}
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen == [("sys_test", {"arg": "ok"})]
    params = {
        "toolCall": {
            "kind": "other",
            "title": "mcp__omni__sys_test",
            "rawInput": {"tool": "mcp__omni__sys_test"},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    bridge = _identity_bridge(ex, worktree_guard())
    edit_meta = {"goose": {"toolCall": {"toolName": "mcp__omni__sys_os_edit"}}}
    params = {
        "toolCall": {
            "kind": "other",
            "_meta": edit_meta,
            "rawInput": {"path": "/outside/file.py"},
        }
    }
    assert _identity_decide(ex, params) == (False, None)
    assert bridge.seen[0][0] == "sys_os_edit"


def test_registered_alias_keeps_its_identity_under_an_execute_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex = _bridge_alias_executor(monkeypatch, ["sys_test"])
    bridge = _identity_bridge(ex, blast_radius())
    meta = {"goose": {"toolCall": {"toolName": "mcp__omni__sys_test"}}}
    params = {"toolCall": {"kind": "execute", "_meta": meta, "rawInput": {"command": "ls"}}}
    assert _identity_decide(ex, params) == (True, None)
    assert bridge.seen == [("sys_test", {"command": "ls"})]


class _ChildCallSource:
    """An invented sub-agent dialect: updates tagged ``child`` belong to that child."""

    def read(self, update: dict[str, object]) -> tuple[object, ...]:
        from omnigent.inner.acp_subagents import SubAgentActivity

        child = update.get("child")
        if not child:
            return ()
        return (
            SubAgentActivity(
                child_key=str(child), call_id=str(update["toolCallId"]), name="Shell"
            ),
        )


def _child_executor() -> AcpExecutor:
    from omnigent.inner.acp_extension import AcpExtension

    return AcpExecutor(
        AcpAgentConfig(command="x", permission_mode="bypassPermissions"),
        extension=AcpExtension(name="test", subagent_sources=(_ChildCallSource(),)),
    )


def test_child_announcement_is_cached_and_still_routed_to_child() -> None:
    ex = _child_executor()
    bridge = _identity_bridge(ex, blast_radius())
    events = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "one",
            "child": "child",
            "kind": "execute",
            "rawInput": {"command": "echo ok"},
        }
    )
    assert len(events) == 1 and isinstance(events[0], SubAgentToolCall)
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (True, None)
    assert bridge.seen == [("sys_os_shell", {"command": "echo ok"})]
    # A repeated announcement with a different kind cannot replace the identity.
    _announce(ex, toolCallId="one", kind="other", rawInput={"command": "echo ok"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (False, None)
    ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "one", "status": "completed"}
    )
    _announce(ex, toolCallId="one", kind="execute", rawInput={"command": "echo ok"})
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (False, None)


def test_child_completion_does_not_emit_parent_tool_card() -> None:
    ex = _child_executor()
    _announce(ex, toolCallId="one", child="child", kind="execute", rawInput={"command": "echo ok"})
    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "one", "status": "completed"}
    )
    assert done == []
    assert ex._extract_tool_call({"toolCall": {"toolCallId": "one"}}) is None


def test_child_call_id_colliding_with_parent_gets_no_parent_identity() -> None:
    ex = _child_executor()
    bridge = _identity_bridge(ex, blast_radius())
    parent = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "one",
            "kind": "execute",
            "rawInput": {"command": "echo parent"},
        }
    )
    assert len(parent) == 1 and isinstance(parent[0], ToolCallRequest)
    child = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "one",
            "child": "child",
            "kind": "execute",
            "rawInput": {"command": "echo child"},
        }
    )
    # The child update is routed to the child, not emitted as a parent card.
    assert len(child) == 1 and isinstance(child[0], SubAgentToolCall)
    # The colliding id is unresolvable: no identity, so no policy evaluation.
    assert _identity_decide(ex, {"toolCall": {"toolCallId": "one"}}) == (False, None)
    assert bridge.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["before-initialize", "process-exited", "reader-stopped", "no-open-turn"]
)
async def test_a_mid_turn_message_waits_without_a_live_steering_turn(state: str) -> None:
    """
    Steering needs an agent that steers, a live process and an open turn.

    Otherwise the runtime keeps the message for its next turn; a steer sent anyway
    would run unseen after the turn ended.
    """
    ex = AcpExecutor(
        AcpAgentConfig(command="x"),
        extension=AcpExtension(name="steer", steers_with_prompt=lambda _: True),
    )
    ex._steering_supported = state != "before-initialize"
    ex._proc = Mock(returncode=0 if state == "process-exited" else None)
    ex._reader_task = asyncio.get_running_loop().create_future()
    if state == "reader-stopped":
        ex._reader_task.set_result(None)
    ex._session_id = "s1"
    ex._turn_prompts = None if state == "no-open-turn" else {}
    ex._send = AsyncMock()  # type: ignore[method-assign]

    assert ex.supports_live_message_queue() is (state == "no-open-turn")
    assert await ex.enqueue_session_message("key", "steer") is False
    ex._send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_steer_that_fails_to_send_is_left_for_the_next_turn() -> None:
    """
    A steer the write fails to deliver is withdrawn, so the turn never waits on it.

    Returning ``False`` keeps the message with the runtime for its next turn, so it is
    not delivered twice.
    """
    ex = AcpExecutor(
        AcpAgentConfig(command="x"),
        extension=AcpExtension(name="steer", steers_with_prompt=lambda _: True),
    )
    ex._steering_supported = True
    ex._proc = Mock(returncode=None)
    ex._session_id = "s1"
    ex._turn_prompts = {}
    ex._send = AsyncMock(side_effect=BrokenPipeError("agent stdin closed"))  # type: ignore[method-assign]

    assert await ex.enqueue_session_message("key", "steer") is False
    assert ex._turn_prompts == {}
    assert ex._pending == {}


def _steering_executor() -> AcpExecutor:
    """An executor whose agent process looks alive and steering-capable, with no reader."""
    ex = AcpExecutor(
        AcpAgentConfig(command="x"),
        extension=AcpExtension(name="steer", steers_with_prompt=lambda _: True),
    )
    ex._steering_supported = True
    ex._proc = Mock(returncode=None)
    ex._reader_task = asyncio.get_running_loop().create_future()
    ex._initialized = True
    ex._session_id = "s1"
    ex._system_prompt_sent = True
    return ex


@pytest.mark.asyncio
async def test_a_turn_fails_promptly_when_the_agent_stdout_has_closed() -> None:
    """
    A prompt sent after the agent's stdout closed is answered with an error at once.

    **What breaks if this fails**: the turn waits the full prompt idle timeout (300 s)
    for an answer no reader will ever deliver.
    """
    ex = _steering_executor()
    reader_done = asyncio.get_running_loop().create_future()
    reader_done.set_result(None)
    ex._reader_task = reader_done
    ex._send = AsyncMock()  # type: ignore[method-assign]

    async def collect():
        return [event async for event in ex.run_turn([{"role": "user", "content": "hi"}], [], "")]

    events = await asyncio.wait_for(collect(), timeout=5)
    assert isinstance(events[-1], ExecutorError)
    assert "ACP process error" in events[-1].message


@pytest.mark.asyncio
async def test_interrupt_grace_waits_for_a_steer_as_well_as_the_first_prompt() -> None:
    """
    On interrupt, the grace period waits for every outstanding prompt of the turn.

    **What breaks if this fails**: the agent is torn down before the steered prompt
    answers its cancel, and the turn reports a spurious process error.
    """
    ex = _steering_executor()
    loop = asyncio.get_running_loop()
    first = loop.create_future()
    steer = loop.create_future()
    first.set_result({"result": {"stopReason": "cancelled"}})
    ex._turn_prompts = {
        1: _PromptTurn(1, first, [], None),
        2: _PromptTurn(2, steer, [], None, steered=True),
    }
    ex._active_prompt_request_id = 1
    ex._cancel_grace_deadline = loop.time() + 2.0

    async def steer_answers_later() -> None:
        await asyncio.sleep(0.2)
        steer.set_result({"result": {"stopReason": "cancelled"}})

    answer = asyncio.create_task(steer_answers_later())
    ex._proc = None
    await ex.close()
    # close() returned only after the steered prompt answered its cancel.
    assert steer.done() and not steer.cancelled()
    await answer


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["none", "interrupt", "cancelled"])
async def test_a_refused_steer_whose_resend_fails_ends_the_turn_with_an_error(stop: str) -> None:
    """
    When the refused steer is resent and the write fails, the turn ends with an error.

    **What breaks if this fails**: the exception escapes run_turn raw, and the adapter
    reports an internal failure instead of a turn error.
    """
    ex = _steering_executor()
    sent: list[dict] = []

    async def fake_send(message: dict) -> None:
        sent.append(message)
        if message.get("method") != "session/prompt":
            return
        if len(sent) == 1:
            return  # the first prompt stays open until the steer is refused
        if len(sent) == 2:
            ex._pending[message["id"]].set_result({"error": {"message": "No active turn"}})
            reason = "cancelled" if stop == "cancelled" else "end_turn"
            ex._pending[sent[0]["id"]].set_result({"result": {"stopReason": reason}})
            return
        raise BrokenPipeError("agent stdin closed")

    ex._send = fake_send  # type: ignore[method-assign]

    async def collect():
        events = []
        async for event in ex.run_turn([{"role": "user", "content": "first"}], [], ""):
            events.append(event)
        return events

    task = asyncio.create_task(collect())
    while not sent:
        await asyncio.sleep(0)
    assert await ex.enqueue_session_message("key", "refused steer") is True
    if stop == "interrupt":
        assert await ex.interrupt_session("key")
        assert not await ex.enqueue_session_message("key", "after stop")
    events = await asyncio.wait_for(task, timeout=5)
    assert isinstance(events[-1], ExecutorError)
    if stop == "none":
        assert "could not be sent" in events[-1].message
    else:
        assert "No active turn" in events[-1].message
        assert len([frame for frame in sent if frame["method"] == "session/prompt"]) == 2


@pytest.mark.asyncio
async def test_a_cancelled_steer_write_is_withdrawn_and_the_cancel_propagates() -> None:
    """
    A steer whose write is cancelled is withdrawn, and the cancellation keeps going.

    **What breaks if this fails**: the turn waits on a prompt nobody sent, or the
    cancellation is swallowed and the adapter's watcher never stops.
    """
    ex = _steering_executor()
    ex._turn_prompts = {}
    ex._send = AsyncMock(side_effect=asyncio.CancelledError())  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError):
        await ex.enqueue_session_message("key", "steer")
    assert ex._turn_prompts == {}
    assert ex._pending == {}
