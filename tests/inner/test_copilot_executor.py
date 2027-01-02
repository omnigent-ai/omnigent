"""Tests for :class:`omnigent.inner.copilot_executor.CopilotExecutor`.

The copilot harness drives the Microsoft Copilot SDK (``microsoft-copilot-sdk``,
imported as ``copilot``). The SDK is replaced with an injected fake module (so
no real backing CLI, GitHub token, or network is needed), letting us exercise
the ``SessionEvent`` → ExecutorEvent mapping, the tool bridge into
``_tool_executor``, persistent-session reuse across turns, the ``databricks-*``
model fallback, usage accumulation, and the failure/lifecycle paths. Live
end-to-end coverage (a real Copilot model invoking a bridged tool) lives in the
gated e2e test.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shlex
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

from omnigent.inner import copilot_executor
from omnigent.inner.copilot_executor import (
    COPILOT_HOST_ENV_VAR,
    CopilotExecutor,
    CopilotGatewayConfig,
    CopilotProviderConfig,
    _accumulate_usage,
    _ambient_github_token,
    _build_copilot_prompt,
    _coerce_args,
    _encode_tool_result,
    _event_data,
    _finalize_usage,
    _permission_policy_input,
    _resolve_model,
    _resolve_reasoning_effort,
    gateway_provider_config,
)
from omnigent.inner.executor import (
    CompactionComplete,
    ExecutorConfig,
    ExecutorError,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.onboarding import copilot_auth
from omnigent.runtime.harnesses._executor_adapter import _bridge_one_dispatch
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result


def _user(content: str, session_id: str = "conv1") -> Message:
    return {"role": "user", "content": content, "session_id": session_id}


def _ev(name: str, **data: Any) -> tuple[str, dict[str, Any]]:
    """A scripted (event-type-name, data) pair."""
    return (name, data)


# ---------------------------------------------------------------------------
# Fake copilot SDK
# ---------------------------------------------------------------------------


class _FakeEvent:
    def __init__(self, name: str, data: dict[str, Any]) -> None:
        self.type = f"SessionEventType.{name}"
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "data": dict(self._data)}


class _FakeSession:
    def __init__(self, state: dict[str, Any], send_exc: Exception | None = None) -> None:
        self._state = state
        self.session_id = f"sdk-session-{len(state['create_kwargs'])}"
        self._handlers: list[Any] = []
        self._send_exc = send_exc

    def on(self, handler: Any) -> Any:
        self._handlers.append(handler)

        def unsub() -> None:
            if handler in self._handlers:
                self._handlers.remove(handler)

        self._state["unsub_calls"] = self._state.get("unsub_calls", 0)
        return _Unsub(self, handler)

    async def send_and_wait(self, prompt: str, *, timeout: float = 60.0) -> Any:
        self._state["sent"].append(prompt)
        await asyncio.sleep(0)
        if self._send_exc is not None and self._state.get("send_exc_remaining", 0) > 0:
            self._state["send_exc_remaining"] -= 1
            raise self._send_exc
        scripts: list[list[tuple[str, dict[str, Any]]]] = self._state["turn_scripts"]
        script = scripts.pop(0) if scripts else []
        final = None
        for name, data in script:
            event = _FakeEvent(name, data)
            for handler in list(self._handlers):
                handler(event)
            if event.type.endswith("ASSISTANT_MESSAGE"):
                final = event
        return final

    async def disconnect(self) -> None:
        self._state["session_closed"] += 1

    async def abort(self) -> None:
        self._state["aborted"] += 1


class _Unsub:
    def __init__(self, session: _FakeSession, handler: Any) -> None:
        self._session = session
        self._handler = handler

    def __call__(self) -> None:
        self._session._state["unsub_calls"] = self._session._state.get("unsub_calls", 0) + 1
        if self._handler in self._session._handlers:
            self._session._handlers.remove(self._handler)


class _PermissionHandler:
    approve_all = "approve_all"


def _install_fake_copilot(
    monkeypatch: pytest.MonkeyPatch,
    turn_scripts: list[list[tuple[str, dict[str, Any]]]] | None = None,
    *,
    create_exc: Exception | None = None,
    start_exc: Exception | None = None,
    send_exc: Exception | None = None,
    send_exc_times: int = 1,
) -> dict[str, Any]:
    """Install a fake ``copilot`` module; return a capture dict.

    *turn_scripts* is one list of scripted events per ``send_and_wait`` call.
    *send_exc*, when set, makes ``send_and_wait`` raise it for the first
    *send_exc_times* calls (then behave normally), so the mid-turn
    ``send_and_wait`` failure path can be exercised and recovery verified.
    """
    state: dict[str, Any] = {
        "client_kwargs": [],
        "create_kwargs": [],
        "resume_calls": [],
        "sent": [],
        "started": 0,
        "client_closed": 0,
        "session_closed": 0,
        "aborted": 0,
        "turn_scripts": list(turn_scripts or []),
        "send_exc_remaining": send_exc_times if send_exc is not None else 0,
    }

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            state["client_kwargs"].append(kwargs)

        async def start(self) -> None:
            state["started"] += 1
            if start_exc is not None:
                raise start_exc

        async def stop(self) -> None:
            state["client_closed"] += 1

        async def create_session(self, **kwargs: Any) -> _FakeSession:
            state["create_kwargs"].append(kwargs)
            if create_exc is not None:
                raise create_exc
            return _FakeSession(state, send_exc=send_exc)

        async def resume_session(self, session_id: str, **kwargs: Any) -> _FakeSession:
            state["resume_calls"].append((session_id, kwargs))
            return _FakeSession(state, send_exc=send_exc)

    class _Tool:
        def __init__(
            self,
            name: str,
            description: str,
            handler: Any = None,
            parameters: Any = None,
            overrides_built_in_tool: bool = False,
            skip_permission: bool = False,
        ) -> None:
            self.name = name
            self.description = description
            self.handler = handler
            self.parameters = parameters
            self.skip_permission = skip_permission

    class _ToolResult:
        def __init__(
            self,
            text_result_for_llm: str = "",
            result_type: str = "success",
            error: str | None = None,
            **_: Any,
        ) -> None:
            self.text_result_for_llm = text_result_for_llm
            self.result_type = result_type
            self.error = error

    class _RuntimeConnection:
        @staticmethod
        def for_spawned_stdio(**kwargs: Any) -> dict[str, Any]:
            return {"transport": "spawned_stdio", **kwargs}

    module = types.ModuleType("copilot")
    module.CopilotClient = _FakeClient  # type: ignore[attr-defined]
    module.RuntimeConnection = _RuntimeConnection  # type: ignore[attr-defined]
    module.Tool = _Tool  # type: ignore[attr-defined]
    module.ToolResult = _ToolResult  # type: ignore[attr-defined]
    module.PermissionHandler = _PermissionHandler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", module)
    # ``copilot.rpc`` re-exports the permission-decision classes the executor's
    # on_permission_request handler returns.
    rpc = types.ModuleType("copilot.rpc")
    rpc.PermissionDecisionApproveOnce = _ApproveOnce  # type: ignore[attr-defined]
    rpc.PermissionDecisionReject = _Reject  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot.rpc", rpc)
    return state


class _ApproveOnce:
    kind = "approve-once"

    def __init__(self, approved_interactively: bool | None = None) -> None:
        self.approved_interactively = approved_interactively


class _Reject:
    kind = "reject"

    def __init__(self, feedback: str | None = None) -> None:
        self.feedback = feedback


def _perm_request(kind: str = "shell", tool_name: str | None = None, **data: Any) -> Any:
    """A fake Copilot ``PermissionRequest`` variant (kind discriminator + to_dict)."""
    return types.SimpleNamespace(
        kind=kind,
        tool_name=tool_name,
        to_dict=lambda: {"kind": kind, **data},
    )


# ---------------------------------------------------------------------------
# Pure helpers (no SDK needed)
# ---------------------------------------------------------------------------


def test_resolve_model_passthrough_and_databricks_drop() -> None:
    assert _resolve_model(None) is None
    assert _resolve_model("claude-haiku-4.5") == "claude-haiku-4.5"
    assert _resolve_model("databricks-claude-opus-4-8") is None


def test_resolve_reasoning_effort() -> None:
    # No config / no effort -> None (model default).
    assert _resolve_reasoning_effort(None) is None
    assert _resolve_reasoning_effort(ExecutorConfig()) is None
    # Supported Copilot levels pass through.
    for level in ("low", "medium", "high", "xhigh"):
        assert (
            _resolve_reasoning_effort(ExecutorConfig(extra={"reasoning_effort": level})) == level
        )
    # Values Copilot can't honor (OpenAI-style) are dropped, not raised.
    assert _resolve_reasoning_effort(ExecutorConfig(extra={"reasoning_effort": "minimal"})) is None
    assert _resolve_reasoning_effort(ExecutorConfig(extra={"reasoning_effort": "none"})) is None


def test_build_prompt_first_turn_history_and_latest() -> None:
    # Multi-message first turn serializes history.
    msgs = [_user("first"), {"role": "assistant", "content": "ok"}, _user("second")]
    prompt = _build_copilot_prompt(msgs, is_first_turn=True)
    assert "Conversation so far:" in prompt and "second" in prompt
    # Single message: just the latest user text.
    assert _build_copilot_prompt([_user("hi")], is_first_turn=True) == "hi"
    assert _build_copilot_prompt([_user("again")], is_first_turn=False) == "again"


def test_coerce_args() -> None:
    assert _coerce_args({"a": 1}) == {"a": 1}
    assert _coerce_args('{"a": 1}') == {"a": 1}
    assert _coerce_args("not json") == {}
    assert _coerce_args(None) == {}
    assert _coerce_args("[1,2]") == {}  # non-dict json


def test_event_data_reads_to_dict() -> None:
    assert _event_data(_FakeEvent("ASSISTANT_MESSAGE_DELTA", {"deltaContent": "x"})) == {
        "deltaContent": "x"
    }


def test_usage_accumulation_and_finalize() -> None:
    acc: dict[str, int] = {}
    _accumulate_usage(
        acc,
        {"inputTokens": 10, "outputTokens": 5, "cacheReadTokens": 2, "cacheWriteTokens": 7},
    )
    _accumulate_usage(acc, {"inputTokens": 3, "outputTokens": 1})
    usage = _finalize_usage(acc)
    assert usage == {
        "input_tokens": 13,
        "output_tokens": 6,
        "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 7,
        "total_tokens": 19,
    }
    assert _finalize_usage({}) is None


@pytest.mark.parametrize(
    ("first_nano_aiu", "second_nano_aiu", "expected_cost"),
    [
        (1_832_000_000, 68_000_000, 0.019),
        (0, 0, 0.0),
        (0, 68_000_000, 0.00068),
        (1_832_000_000, 0, 0.01832),
    ],
)
def test_usage_accumulates_copilot_aic_cost(
    first_nano_aiu: int, second_nano_aiu: int, expected_cost: float
) -> None:
    # ``copilotUsage.totalNanoAiu`` (the authoritative AI-credit cost) is summed
    # across the turn's usage events and converted to ``cost_usd`` in finalize:
    # 1 AIC = 1e9 nano-AIU = $0.01, so nano-AIU / 1e11 = USD.
    acc: dict[str, int] = {}
    _accumulate_usage(
        acc,
        {"inputTokens": 10, "outputTokens": 2, "copilotUsage": {"totalNanoAiu": first_nano_aiu}},
    )
    _accumulate_usage(
        acc,
        {"inputTokens": 3, "outputTokens": 1, "copilotUsage": {"totalNanoAiu": second_nano_aiu}},
    )
    usage = _finalize_usage(acc)
    assert usage is not None
    assert usage["input_tokens"] == 13
    assert usage["cost_usd"] == pytest.approx(expected_cost)
    # The private accumulator key must not leak into the usage dict.
    assert "_cost_nano_aiu" not in usage


def test_usage_without_copilot_cost_omits_cost_usd() -> None:
    # A usage event with no ``copilotUsage`` block yields no ``cost_usd`` key,
    # so the catalog cost path stays in charge for those turns.
    acc: dict[str, int] = {}
    _accumulate_usage(acc, {"inputTokens": 5, "outputTokens": 1})
    usage = _finalize_usage(acc)
    assert usage is not None
    assert "cost_usd" not in usage


def test_ambient_github_token_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    # Stub the gh-CLI fallback: this test pins env-var precedence, and the dev
    # machine running it may well have a real ``gh`` login.
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: None)
    assert _ambient_github_token() is None
    monkeypatch.setenv("GITHUB_TOKEN", "gho_c")
    monkeypatch.setenv("GH_TOKEN", "gho_b")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_a")
    assert _ambient_github_token() == "gho_a"


def test_ambient_github_token_falls_back_to_gh_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """No token env var but a ``gh auth login`` session: use the gh token.

    Copilot only picks a ``gh`` login up by reading ``oauth_token`` out of
    ``~/.config/gh/hosts.yml``, which is absent when ``gh`` keeps the token in an
    OS keychain (the default on macOS) — so a logged-in user looks
    credential-less and the session fails to authenticate.
    """
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: "gho_from_gh")
    assert _ambient_github_token() == "gho_from_gh"


def test_ambient_github_token_prefers_env_over_gh_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_env")
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: "gho_from_gh")
    assert _ambient_github_token() == "gho_env"


def test_gh_cli_token_requested_for_configured_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A GHE user's gh token must be fetched for their host, not github.com."""
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(copilot_executor, "_AMBIENT_HOST", "acme.ghe.com")
    seen: list[str | None] = []

    def _fake(host: str | None = None) -> str:
        seen.append(host)
        return "gho_ghe"

    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", _fake)
    assert _ambient_github_token() == "gho_ghe"
    assert seen == ["acme.ghe.com"]


def test_host_env_var_spelling_matches_onboarding() -> None:
    """The executor spells the CLI's host env var itself (onboarding is lazy-imported)."""
    assert COPILOT_HOST_ENV_VAR == copilot_auth.COPILOT_HOST_ENV_VAR


async def test_github_host_exported_for_bundled_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK has no host parameter, so the GHE host reaches the CLI through
    its runtime env copy, never the process env."""
    state = _install_fake_copilot(monkeypatch, [[]])
    monkeypatch.delenv(COPILOT_HOST_ENV_VAR, raising=False)
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_x")
    monkeypatch.setenv("UNRELATED_VAR", "kept")
    ex = CopilotExecutor(github_host="acme.ghe.com")
    assert ex._github_host == "acme.ghe.com"
    async for _ in ex.run_turn([_user("hi")], tools=[], system_prompt=""):
        pass
    runtime_env = state["client_kwargs"][0]["runtime"]["env"]
    assert runtime_env[COPILOT_HOST_ENV_VAR] == "acme.ghe.com"
    assert runtime_env["UNRELATED_VAR"] == "kept"
    assert COPILOT_HOST_ENV_VAR not in os.environ


async def test_hostless_executor_clears_a_leftover_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hostless executor must not inherit a host another one left in the env."""
    state = _install_fake_copilot(monkeypatch, [[]])
    monkeypatch.setenv(COPILOT_HOST_ENV_VAR, "stale.ghe.com")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_x")
    monkeypatch.setattr(copilot_executor, "_AMBIENT_HOST", None)
    monkeypatch.setattr(copilot_auth, "copilot_github_host", lambda config=None: None)
    ex = CopilotExecutor()
    assert ex._github_host is None
    async for _ in ex.run_turn([_user("hi")], tools=[], system_prompt=""):
        pass
    assert COPILOT_HOST_ENV_VAR not in state["client_kwargs"][0]["runtime"]["env"]
    assert os.environ[COPILOT_HOST_ENV_VAR] == "stale.ghe.com"


def test_capabilities() -> None:
    ex = CopilotExecutor(github_token="fixture-token")
    assert ex.supports_streaming() is True
    assert ex.supports_tool_calling() is True
    assert ex.handles_tools_internally() is True
    assert ex.supports_live_message_queue() is True
    assert ex.preserves_message_content_blocks() is True


# ---------------------------------------------------------------------------
# Tool-result encoding + bridge (needs the fake ToolResult)
# ---------------------------------------------------------------------------


def test_encode_tool_result_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_copilot(monkeypatch)
    ok = _encode_tool_result("plain text")
    assert ok.text_result_for_llm == "plain text" and ok.result_type == "success"
    err = _encode_tool_result({"error": "boom"})
    assert err.result_type == "failure" and "boom" in err.error
    blocked = _encode_tool_result({"blocked": True, "reason": "policy"})
    assert blocked.result_type == "failure"
    js = _encode_tool_result({"value": 1})
    assert js.result_type == "success" and "value" in js.text_result_for_llm


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.asyncio
async def test_image_tool_dispatch_preserves_text_and_status(
    monkeypatch: pytest.MonkeyPatch, is_error: bool
) -> None:
    _install_fake_copilot(monkeypatch)
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": "Image tool evidence"},
            {
                "type": "image",
                "mimeType": "image/gif",
                "data": "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7",
            },
            {"type": "text", "text": "Trailing detail"},
        ],
        is_error=is_error,
    )

    async def dispatch_tool(**kwargs: object) -> str:
        assert kwargs["name"] == "image_tool"
        return output

    ctx: Any = types.SimpleNamespace(dispatch_tool=dispatch_tool)

    async def tool_executor(name: str, args: dict[str, Any]) -> object:
        return await _bridge_one_dispatch(ctx, "copilot", name, args)

    ex = CopilotExecutor(github_token="fixture-token")
    ex._tool_executor = tool_executor
    handler = ex._make_handler("image_tool")
    result = await handler(types.SimpleNamespace(arguments={}, tool_call_id="image-call"))

    assert result.text_result_for_llm == output
    assert json.loads(result.text_result_for_llm) == json.loads(output)
    assert result.result_type == ("failure" if is_error else "success")
    assert result.error == (result.text_result_for_llm if is_error else None)


@pytest.mark.parametrize(
    ("payload", "result_type"),
    [
        ('{"error": "string payload"}', "success"),
        ({"result": '{"error":"documentation example"}'}, "success"),
        ({"content": {"blocked": True}}, "success"),
        ({"cancelled": True}, "success"),
        ({"cancelled": True, "blocked": True}, "failure"),
        ({"cancelled": True, "error": "boom"}, "failure"),
    ],
)
def test_encode_tool_result_preserves_ordinary_payload_and_cancellation_behavior(
    monkeypatch: pytest.MonkeyPatch, payload: object, result_type: str
) -> None:
    _install_fake_copilot(monkeypatch)

    result = _encode_tool_result(payload)

    assert result.text_result_for_llm == (
        payload if isinstance(payload, str) else json.dumps(payload)
    )
    assert result.result_type == result_type


@pytest.mark.asyncio
async def test_bridged_tool_handler_routes_to_tool_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="fixture-token")
    seen: list[tuple[str, dict[str, Any]]] = []

    async def fake_exec(name: str, args: dict[str, Any]) -> Any:
        seen.append((name, args))
        return {"ok": True}

    ex._tool_executor = fake_exec
    handler = ex._make_handler("sys_session_send")
    invocation = types.SimpleNamespace(arguments={"x": 1}, tool_call_id="c1")
    result = await handler(invocation)
    assert seen == [("sys_session_send", {"x": 1})]
    assert result.result_type == "success"


@pytest.mark.asyncio
async def test_bridged_tool_handler_surfaces_exception_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="fixture-token")

    async def boom(name: str, args: dict[str, Any]) -> Any:
        raise RuntimeError("kaboom")

    ex._tool_executor = boom
    handler = ex._make_handler("sys_x")
    result = await handler(types.SimpleNamespace(arguments={}, tool_call_id="c"))
    assert result.result_type == "failure" and "kaboom" in result.error


# ---------------------------------------------------------------------------
# run_turn (fake SDK)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_turn_streams_text_reasoning_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("ASSISTANT_REASONING_DELTA", deltaContent="thinking…"),
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="PO"),
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="NG"),
                _ev("ASSISTANT_USAGE", model="claude-haiku-4.5", inputTokens=10, outputTokens=2),
                _ev("ASSISTANT_MESSAGE", content="PONG"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    texts = [e.text for e in events if isinstance(e, TextChunk)]
    reasoning = [e for e in events if isinstance(e, ReasoningChunk)]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert "".join(texts) == "PONG"
    assert reasoning and reasoning[0].delta == "thinking…"
    assert completes and completes[0].response == "PONG"
    assert completes[0].usage == {
        "input_tokens": 10,
        "output_tokens": 2,
        "total_tokens": 12,
    }
    # github.token threaded to the client; unsubscribed after the turn.
    assert state["client_kwargs"][0]["github"] == {"token": "gho_x"}
    assert state["unsub_calls"] >= 1
    await ex.close()


@pytest.mark.asyncio
async def test_run_turn_emits_compaction_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    # A successful SDK compaction surfaces as a CompactionComplete (before
    # TurnComplete) so the runner persists a compaction item and a resumed
    # session skips replaying the full transcript.
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("SESSION_COMPACTION_START", conversationTokens=120000),
                _ev("ASSISTANT_USAGE", model="claude-haiku-4.5", inputTokens=5, outputTokens=1),
                _ev(
                    "SESSION_COMPACTION_COMPLETE",
                    success=True,
                    summaryContent="summary of the conversation so far",
                    postCompactionTokens=4200,
                    preCompactionTokens=120000,
                    tokensRemoved=115800,
                    messagesRemoved=42,
                ),
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="done"),
                _ev("ASSISTANT_MESSAGE", content="done"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    comps = [e for e in events if isinstance(e, CompactionComplete)]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert len(comps) == 1
    assert comps[0].summary == "summary of the conversation so far"
    assert comps[0].token_count == 4200
    assert comps[0].model == "claude-haiku-4.5"
    assert comps[0].compacted_messages is None
    # CompactionComplete must precede TurnComplete (runner persists it first).
    assert events.index(comps[0]) < events.index(completes[0])
    assert completes and completes[0].response == "done"
    await ex.close()


@pytest.mark.asyncio
async def test_compaction_without_summary_uses_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No summaryContent -> synthetic placeholder; missing postCompactionTokens -> 0.
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("SESSION_COMPACTION_COMPLETE", success=True),
                _ev("ASSISTANT_MESSAGE", content="ok"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    comps = [e for e in events if isinstance(e, CompactionComplete)]
    assert len(comps) == 1
    assert comps[0].summary.startswith("[GitHub Copilot compaction")
    assert comps[0].token_count == 0
    await ex.close()


@pytest.mark.asyncio
async def test_failed_compaction_emits_no_event(monkeypatch: pytest.MonkeyPatch) -> None:
    # A failed/aborted compaction (success=False) must emit nothing.
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("SESSION_COMPACTION_COMPLETE", success=False, error="compaction failed"),
                _ev("ASSISTANT_MESSAGE", content="ok"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    assert not [e for e in events if isinstance(e, CompactionComplete)]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert completes and completes[0].response == "ok"
    await ex.close()


@pytest.mark.asyncio
async def test_run_turn_tool_call_request_and_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev(
                    "TOOL_EXECUTION_START",
                    toolName="sys_session_send",
                    toolCallId="c1",
                    arguments={"to": "x"},
                ),
                _ev("TOOL_EXECUTION_COMPLETE", toolCallId="c1", success=True, result="done"),
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="ok"),
                _ev("ASSISTANT_MESSAGE", content="ok"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    reqs = [e for e in events if isinstance(e, ToolCallRequest)]
    comps = [e for e in events if isinstance(e, ToolCallComplete)]
    assert reqs and reqs[0].name == "sys_session_send" and reqs[0].args == {"to": "x"}
    assert comps and comps[0].name == "sys_session_send"
    assert comps[0].status == ToolCallStatus.SUCCESS
    assert comps[0].result == "done" and comps[0].error is None
    await ex.close()


@pytest.mark.asyncio
async def test_run_turn_tool_complete_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("TOOL_EXECUTION_START", toolName="sys_x", toolCallId="c1"),
                _ev(
                    "TOOL_EXECUTION_COMPLETE",
                    toolCallId="c1",
                    success=False,
                    error={"message": "tool blew up", "code": "ENOENT"},
                ),
                _ev("ASSISTANT_MESSAGE", content="done"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    comps = [e for e in events if isinstance(e, ToolCallComplete)]
    assert comps and comps[0].status == ToolCallStatus.ERROR
    # The SDK delivers ``error`` as a {"message", "code"} object; the executor
    # surfaces the message, not the dict's Python repr.
    assert comps[0].error == "tool blew up"
    await ex.close()


@pytest.mark.asyncio
async def test_run_turn_session_error_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_copilot(
        monkeypatch,
        [[_ev("SESSION_ERROR", message="model exploded")]],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "model exploded" in errors[0].message


@pytest.mark.asyncio
async def test_session_reused_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [
            [_ev("ASSISTANT_MESSAGE", content="one")],
            [_ev("ASSISTANT_MESSAGE", content="two")],
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    _ = [e async for e in ex.run_turn([_user("first")], [], "SYS")]
    _ = [e async for e in ex.run_turn([_user("second")], [], "SYS")]
    # One create_session for two same-config turns.
    assert len(state["create_kwargs"]) == 1
    assert state["sent"] == ["first", "second"]
    await ex.close()


@pytest.mark.asyncio
async def test_session_restart_on_system_prompt_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [
            [_ev("ASSISTANT_MESSAGE", content="one")],
            [_ev("ASSISTANT_MESSAGE", content="two")],
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    _ = [e async for e in ex.run_turn([_user("first")], [], "SYS-A")]
    _ = [e async for e in ex.run_turn([_user("second")], [], "SYS-B")]
    # System prompt changed → fresh session created, old client stopped.
    assert len(state["create_kwargs"]) == 2
    assert state["client_closed"] >= 1
    await ex.close()


@pytest.mark.asyncio
async def test_system_message_and_model_threaded(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    ex = CopilotExecutor(github_token="gho_x", model="databricks-claude-opus-4-8")
    _ = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    kwargs = state["create_kwargs"][0]
    # databricks-* model dropped to None (auto-select).
    assert kwargs["model"] is None
    # system prompt delivered as an append-mode system_message.
    assert kwargs["system_message"] == {"mode": "append", "content": "SYS"}
    # native-tool permission requests route through the policy-gating handler.
    assert kwargs["permissions"] == {"on_request": ex._on_permission_request}
    await ex.close()


@pytest.mark.asyncio
async def test_sdk_v2_grouped_client_and_session_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SDK 2.x takes grouped options and must spawn the CLI over stdio, not in-process."""
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    work_dir = str(tmp_path)
    ex = CopilotExecutor(github_token="gho_x", cwd=work_dir)
    tools = [{"name": "sys_echo", "description": "", "parameters": {"type": "object"}}]
    _ = [e async for e in ex.run_turn([_user("hi")], tools, "SYS")]
    client_kwargs = state["client_kwargs"][0]
    assert client_kwargs["mode"] == "coding-agent"
    assert client_kwargs["runtime"]["transport"] == "spawned_stdio"
    assert client_kwargs["runtime"]["working_directory"] == work_dir
    assert isinstance(client_kwargs["runtime"]["env"], dict)
    assert client_kwargs["observability"] == {"log_level": "error"}
    create_kwargs = state["create_kwargs"][0]
    assert create_kwargs["events"] == {
        "streaming": True,
        "include_sub_agent_streaming_events": True,
    }
    assert create_kwargs["working_directory"] == work_dir
    assert [tool.name for tool in create_kwargs["tools"]["definitions"]] == ["sys_echo"]
    assert create_kwargs["tools"]["definitions"][0].skip_permission is True
    await ex.close()


@pytest.mark.asyncio
async def test_real_sdk_serializes_executor_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Drive the installed SDK up to its ``session.create`` RPC and check the wire payload."""
    copilot = pytest.importorskip("copilot")
    assert hasattr(copilot, "RuntimeConnection"), "requires microsoft-copilot-sdk 2.x"
    # A pinned runtime path stops the real client from downloading the CLI.
    monkeypatch.setenv("COPILOT_CLI_PATH", str(tmp_path / "copilot-runtime"))
    monkeypatch.delenv(COPILOT_HOST_ENV_VAR, raising=False)
    captured: dict[str, Any] = {}

    class _RpcCaptured(Exception):
        pass

    class _FakeRpc:
        async def request(self, method: str, params: dict[str, Any], **_: Any) -> None:
            captured[method] = params
            raise _RpcCaptured

    async def _start(client: Any) -> None:
        captured["client"] = client
        client._client = _FakeRpc()

    monkeypatch.setattr(copilot.CopilotClient, "start", _start)
    ex = CopilotExecutor(github_token="gho_x", github_host="acme.ghe.com", cwd=str(tmp_path))
    tools = [{"name": "sys_echo", "description": "echo", "parameters": {"type": "object"}}]
    events = [
        e
        async for e in ex.run_turn(
            [_user("hi")], tools, "SYS", ExecutorConfig(extra={"reasoning_effort": "high"})
        )
    ]
    assert len(events) == 1 and isinstance(events[0], ExecutorError)

    options = captured["client"]._options
    assert options.mode == "coding-agent"
    assert options.github_token == "gho_x"
    assert options.log_level == "error"
    assert options.connection.working_directory == str(tmp_path)
    assert options.connection.env[COPILOT_HOST_ENV_VAR] == "acme.ghe.com"
    assert COPILOT_HOST_ENV_VAR not in os.environ

    payload = captured["session.create"]
    assert payload["workingDirectory"] == str(tmp_path)
    assert payload["systemMessage"] == {"mode": "append", "content": "SYS"}
    assert payload["permissions"]["request"] is True
    assert payload["events"]["streaming"] is True
    assert payload["inference"]["reasoningEffort"] == "high"
    [tool] = payload["tools"]["definitions"]
    assert tool["name"] == "sys_echo" and tool["skipPermission"] is True
    await ex.close()


@pytest.mark.asyncio
async def test_real_sdk_serializes_gateway_create_and_resume_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Drive the installed SDK through gateway ``session.create`` and ``session.resume``."""
    copilot = pytest.importorskip("copilot")
    assert hasattr(copilot, "RuntimeConnection"), "requires microsoft-copilot-sdk 2.x"
    monkeypatch.setenv("COPILOT_CLI_PATH", str(tmp_path / "copilot-runtime"))
    captured: list[tuple[str, dict[str, Any]]] = []
    clients: list[Any] = []

    class _FakeRpc:
        async def request(self, method: str, params: dict[str, Any], **_: Any) -> dict[str, Any]:
            captured.append((method, params))
            if method in ("session.create", "session.resume"):
                return {"sessionId": params["sessionId"]}
            return {}

    async def _start(client: Any) -> None:
        clients.append(client)
        client._client = _FakeRpc()

    async def _send_and_wait(self: Any, prompt: str, *, timeout: float) -> Any:
        return _FakeEvent("ASSISTANT_MESSAGE", {"content": "ok"})

    monkeypatch.setattr(copilot.CopilotClient, "start", _start)
    monkeypatch.setattr(copilot.CopilotSession, "send_and_wait", _send_and_wait)

    ex = CopilotExecutor(
        model="databricks/databricks-gpt-5-5",
        cwd=str(tmp_path),
        gateway=_gateway(tmp_path),
    )
    first = [
        e
        async for e in ex.run_turn(
            [_user("first")], [], "SYS", ExecutorConfig(extra={"reasoning_effort": "medium"})
        )
    ]
    assert [e.response for e in first if isinstance(e, TurnComplete)] == ["ok"]

    # Age the bearer past its refresh interval so the next turn triggers ``session.resume``.
    ex._session_states["conv1"].token_minted_at -= 901
    second = [
        e
        async for e in ex.run_turn(
            [_user("second")], [], "SYS", ExecutorConfig(extra={"reasoning_effort": "medium"})
        )
    ]
    assert [e.response for e in second if isinstance(e, TurnComplete)] == ["ok"]

    options = clients[0]._options
    assert options.mode == "coding-agent"
    assert options.use_logged_in_user is False
    assert options.github_token is None

    rpc_by_method = dict(captured)
    create_payload = rpc_by_method["session.create"]
    assert create_payload["model"] == "databricks-gpt-5-5"
    assert create_payload["github"]["capi"] == {"enabled": False}
    create_inference = create_payload["inference"]
    assert create_inference["defaultProvider"] == "databricks"
    assert create_inference["models"] == [{"id": "databricks-gpt-5-5", "provider": "databricks"}]
    assert create_inference["reasoningEffort"] == "medium"
    [create_provider] = create_inference["providers"]
    assert create_provider["name"] == "databricks"
    assert create_provider["type"] == "openai"
    assert create_provider["wireApi"] == "responses"
    assert create_provider["bearerToken"] == "fixture-bearer-1"

    resume_payload = rpc_by_method["session.resume"]
    assert resume_payload["sessionId"] == create_payload["sessionId"]
    assert resume_payload["model"] == "databricks-gpt-5-5"
    assert resume_payload["github"]["capi"] == {"enabled": False}
    resume_inference = resume_payload["inference"]
    assert resume_inference["defaultProvider"] == "databricks"
    assert resume_inference["models"] == [{"id": "databricks-gpt-5-5", "provider": "databricks"}]
    [resume_provider] = resume_inference["providers"]
    assert resume_provider["name"] == "databricks"
    assert resume_provider["bearerToken"] == "fixture-bearer-2"
    await ex.close()


@pytest.mark.asyncio
async def test_reasoning_effort_threaded_to_create_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    ex = CopilotExecutor(github_token="gho_x")
    _ = [
        e
        async for e in ex.run_turn(
            [_user("hi")], [], "SYS", ExecutorConfig(extra={"reasoning_effort": "high"})
        )
    ]
    # The /reasoning pick reaches the SDK's create_session.
    assert state["create_kwargs"][0]["inference"]["reasoning_effort"] == "high"
    await ex.close()


@pytest.mark.asyncio
async def test_reasoning_effort_omitted_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    ex = CopilotExecutor(github_token="gho_x")
    _ = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    # No effort pinned -> None, so the model uses its default.
    assert state["create_kwargs"][0]["inference"]["reasoning_effort"] is None
    await ex.close()


@pytest.mark.asyncio
async def test_session_restart_on_reasoning_effort_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [
            [_ev("ASSISTANT_MESSAGE", content="one")],
            [_ev("ASSISTANT_MESSAGE", content="two")],
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    _ = [
        e
        async for e in ex.run_turn(
            [_user("first")], [], "SYS", ExecutorConfig(extra={"reasoning_effort": "low"})
        )
    ]
    _ = [
        e
        async for e in ex.run_turn(
            [_user("second")], [], "SYS", ExecutorConfig(extra={"reasoning_effort": "high"})
        )
    ]
    # Reasoning effort is fixed at session creation, so a change recreates it.
    assert len(state["create_kwargs"]) == 2
    assert [k["inference"]["reasoning_effort"] for k in state["create_kwargs"]] == ["low", "high"]
    assert state["client_closed"] >= 1
    await ex.close()


@pytest.mark.asyncio
async def test_relative_cwd_resolved_to_absolute(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Copilot SDK rejects a relative working_directory; a spec / os_env can
    # hand us ``.``, so the executor must resolve it to an absolute path.
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    ex = CopilotExecutor(github_token="gho_x", cwd=".")
    _ = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    client_wd = state["client_kwargs"][0]["runtime"]["working_directory"]
    session_wd = state["create_kwargs"][0]["working_directory"]
    import os as _os

    assert _os.path.isabs(client_wd) and _os.path.isabs(session_wd)
    await ex.close()


@pytest.mark.asyncio
async def test_ensure_session_failure_surfaces_executor_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(monkeypatch, [], create_exc=RuntimeError("bad token"))
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "bad token" in errors[0].message


@pytest.mark.asyncio
async def test_start_failure_stops_client_no_orphan(monkeypatch: pytest.MonkeyPatch) -> None:
    # client.start() spawns the bundled CLI subprocess before connecting; a
    # start failure must still call client.stop() (via _safe_stop) so that
    # subprocess is reaped, not orphaned.
    state = _install_fake_copilot(monkeypatch, [], start_exc=RuntimeError("start blew up"))
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "start blew up" in errors[0].message
    # The started client was stopped (subprocess reaped), not leaked.
    assert state["started"] == 1
    assert state["client_closed"] >= 1


@pytest.mark.asyncio
async def test_error_after_partial_text_is_not_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    # A SESSION_ERROR / MODEL_CALL_FAILURE after partial text streamed, with no
    # successful final ASSISTANT_MESSAGE, must surface as an ExecutorError — not
    # a clean TurnComplete carrying the partial text (which would mask the
    # failure).
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="partial..."),
                _ev("MODEL_CALL_FAILURE", errorMessage="model call failed mid-stream"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert errors and "model call failed mid-stream" in errors[0].message
    assert not completes  # the turn is failed, not reported complete


# ---------------------------------------------------------------------------
# Policy gates (PHASE_LLM_REQUEST / PHASE_LLM_RESPONSE) — parity with the
# cursor / pi / claude-sdk executors.
# ---------------------------------------------------------------------------


def _verdict(action: str, reason: str = "") -> Any:
    return types.SimpleNamespace(action=action, reason=reason)


@pytest.mark.asyncio
async def test_policy_request_deny_blocks_before_send(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(
        monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="must not send")]]
    )
    ex = CopilotExecutor(github_token="gho_x")

    async def deny_request(phase: str, ctx: dict[str, Any]) -> Any:
        if phase == "PHASE_LLM_REQUEST":
            return _verdict("POLICY_ACTION_DENY", "blocked req")
        return _verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = deny_request
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert errors and "call denied by policy: blocked req" in errors[0].message
    assert not completes
    assert state["sent"] == []  # denied before send_and_wait ran
    await ex.close()


@pytest.mark.asyncio
async def test_policy_response_deny_blocks_turn_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="leaked"),
                _ev("ASSISTANT_MESSAGE", content="leaked"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")

    async def deny_response(phase: str, ctx: dict[str, Any]) -> Any:
        if phase == "PHASE_LLM_RESPONSE":
            return _verdict("POLICY_ACTION_DENY", "bad output")
        return _verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = deny_response
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert errors and "response denied by policy: bad output" in errors[0].message
    assert not completes
    await ex.close()


@pytest.mark.asyncio
async def test_policy_allow_consults_both_phases_and_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="hi"),
                _ev("ASSISTANT_MESSAGE", content="hi"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    phases: list[str] = []

    async def allow(phase: str, ctx: dict[str, Any]) -> Any:
        phases.append(phase)
        return _verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = allow
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert completes and completes[0].response == "hi"
    assert phases == ["PHASE_LLM_REQUEST", "PHASE_LLM_RESPONSE"]
    await ex.close()


# ---------------------------------------------------------------------------
# Native-tool permission gating (on_permission_request -> PHASE_TOOL_CALL).
# ---------------------------------------------------------------------------


def test_permission_policy_input_name_and_args() -> None:
    # mcp/custom-tool/hook carry tool_name; others fall back to the kind.
    assert _permission_policy_input(_perm_request("mcp", tool_name="fetch", url="x")) == (
        "fetch",
        {"kind": "mcp", "url": "x"},
    )
    assert _permission_policy_input(_perm_request("shell", fullCommandText="ls")) == (
        "shell",
        {"kind": "shell", "fullCommandText": "ls", "command": "ls"},
    )


@pytest.mark.asyncio
async def test_permission_policy_deny_rejects_native_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    seen: list[tuple[str, dict[str, Any]]] = []

    async def deny(phase: str, ctx: dict[str, Any]) -> Any:
        seen.append((phase, ctx))
        return _verdict("POLICY_ACTION_DENY", "blast radius")

    ex._policy_evaluator = deny
    req = _perm_request("shell", fullCommandText="echo blocked")
    decision = await ex._on_permission_request(req, {"session_id": "conv1"})
    assert decision.kind == "reject"
    assert "blast radius" in decision.feedback
    # The native tool was evaluated at the tool-call phase with name + arguments.
    assert seen == [
        (
            "PHASE_TOOL_CALL",
            {
                "name": "shell",
                "arguments": {
                    "kind": "shell",
                    "fullCommandText": "echo blocked",
                    "command": "echo blocked",
                },
            },
        )
    ]
    await ex.close()


@pytest.mark.asyncio
async def test_permission_policy_allow_approves_native_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    async def allow(phase: str, ctx: dict[str, Any]) -> Any:
        return _verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = allow
    decision = await ex._on_permission_request(_perm_request("write", fileName="a.py"), {})
    assert decision.kind == "approve-once"
    await ex.close()


@pytest.mark.asyncio
async def test_permission_no_policy_approves(monkeypatch: pytest.MonkeyPatch) -> None:
    # No policy evaluator wired -> preserve the SDK's default-approve behavior.
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")
    decision = await ex._on_permission_request(_perm_request("read", path="/x"), {})
    assert decision.kind == "approve-once"
    await ex.close()


@pytest.mark.asyncio
async def test_permission_elicitation_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    # No policy evaluator; elicitation handler approves -> approve-once.
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    async def approve(name: str, args: dict[str, Any]) -> bool:
        return True

    ex._elicitation_handler = approve
    decision = await ex._on_permission_request(_perm_request("shell", fullCommandText="ls"), {})
    assert decision.kind == "approve-once"
    await ex.close()


@pytest.mark.asyncio
async def test_permission_elicitation_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    # No policy evaluator; elicitation handler denies -> reject with UI message.
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    async def deny(name: str, args: dict[str, Any]) -> bool:
        return False

    ex._elicitation_handler = deny
    req = _perm_request("shell", fullCommandText="rm -rf /")
    decision = await ex._on_permission_request(req, {})
    assert decision.kind == "reject"
    assert "approval UI" in decision.feedback
    await ex.close()


@pytest.mark.asyncio
async def test_permission_policy_deny_skips_elicitation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Policy DENY short-circuits before elicitation handler is reached.
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    elicitation_called = False

    async def deny_policy(phase: str, ctx: dict[str, Any]) -> Any:
        return _verdict("POLICY_ACTION_DENY", "blast radius")

    async def elicitation(name: str, args: dict[str, Any]) -> bool:
        nonlocal elicitation_called
        elicitation_called = True
        return True

    ex._policy_evaluator = deny_policy
    ex._elicitation_handler = elicitation
    req = _perm_request("shell", fullCommandText="rm -rf /")
    decision = await ex._on_permission_request(req, {})
    assert decision.kind == "reject"
    assert "blast radius" in decision.feedback
    assert not elicitation_called
    await ex.close()


@pytest.mark.asyncio
async def test_permission_policy_allow_then_elicitation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Policy ALLOW proceeds to elicitation stage.
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    elicitation_calls: list[str] = []

    async def allow_policy(phase: str, ctx: dict[str, Any]) -> Any:
        return _verdict("POLICY_ACTION_ALLOW")

    async def elicitation(name: str, args: dict[str, Any]) -> bool:
        elicitation_calls.append(name)
        return True

    ex._policy_evaluator = allow_policy
    ex._elicitation_handler = elicitation
    decision = await ex._on_permission_request(_perm_request("write", fileName="a.py"), {})
    assert decision.kind == "approve-once"
    assert elicitation_calls == ["write"]
    await ex.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("managed_required", "managed_settings", "policy", "human", "expected"),
    [
        # No human handler: managed flags turn the default approve into a reject.
        (False, False, None, None, "approve-once"),
        (True, False, None, None, "managed"),
        (False, True, None, None, "managed"),
        (True, True, "POLICY_ACTION_ALLOW", None, "managed"),
        # Policy hard-deny still wins first.
        (True, True, "POLICY_ACTION_DENY", None, "policy"),
        # A human handler decides even when managed approval is required.
        (True, True, None, True, "approve-once"),
        (True, False, None, False, "approval UI"),
    ],
)
async def test_permission_managed_approval_matrix(
    monkeypatch: pytest.MonkeyPatch,
    managed_required: bool,
    managed_settings: bool,
    policy: str | None,
    human: bool | None,
    expected: str,
) -> None:
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")
    if policy is not None:

        async def evaluate(phase: str, ctx: dict[str, Any]) -> Any:
            return _verdict(policy, "blocked")

        ex._policy_evaluator = evaluate
    if human is not None:

        async def elicit(name: str, args: dict[str, Any]) -> bool:
            return human

        ex._elicitation_handler = elicit
    req = _perm_request("shell", fullCommandText="ls")
    req.managed_approval_required = managed_required
    decision = await ex._on_permission_request(
        req, {"session_id": "conv1", "managed_settings_enabled": managed_settings}
    )
    if expected == "approve-once":
        assert decision.kind == "approve-once"
    else:
        assert decision.kind == "reject"
        feedback = {"managed": "Managed approval required", "policy": "Omnigent policy"}
        assert feedback.get(expected, expected) in decision.feedback
    await ex.close()


def _install_blocking_constructor(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    """Make the fake ``CopilotClient`` constructor block until released."""
    module = sys.modules["copilot"]
    entered = threading.Event()
    release = threading.Event()

    class _BlockingClient(module.CopilotClient):  # type: ignore[name-defined, misc]
        def __init__(self, **kwargs: Any) -> None:
            entered.set()
            assert release.wait(timeout=10)
            super().__init__(**kwargs)

    monkeypatch.setattr(module, "CopilotClient", _BlockingClient)
    return entered, release


@pytest.mark.asyncio
async def test_client_construction_runs_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK2 constructor may download the runtime synchronously; the loop must stay free."""
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    entered, release = _install_blocking_constructor(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    async def run() -> list[Any]:
        return [e async for e in ex.run_turn([_user("hi")], [], "SYS")]

    turn = asyncio.create_task(run())
    assert await asyncio.to_thread(entered.wait, 10)
    # The constructor is still blocked; another coroutine can run meanwhile.
    loop_ran = asyncio.Event()
    asyncio.get_running_loop().call_soon(loop_ran.set)
    await asyncio.wait_for(loop_ran.wait(), timeout=5)
    assert not turn.done() and state["started"] == 0
    release.set()
    events = await asyncio.wait_for(turn, timeout=10)
    assert any(isinstance(e, TurnComplete) for e in events)
    assert state["started"] == 1
    await ex.close()


@pytest.mark.asyncio
async def test_interrupt_during_client_construction_never_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    entered, release = _install_blocking_constructor(monkeypatch)
    ex = CopilotExecutor(github_token="gho_x")

    async def run() -> list[Any]:
        return [e async for e in ex.run_turn([_user("hi")], [], "SYS")]

    turn = asyncio.create_task(run())
    assert await asyncio.to_thread(entered.wait, 10)
    assert await ex.interrupt_session("conv1") is True
    release.set()
    assert await asyncio.wait_for(turn, timeout=10) == []
    assert state["started"] == 0 and state["create_kwargs"] == [] and state["sent"] == []
    await ex.close()
    assert state["client_closed"] == 0


@pytest.mark.asyncio
async def test_interrupt_during_session_create_stops_once_without_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    module = sys.modules["copilot"]
    create_entered = asyncio.Event()
    create_release = asyncio.Event()

    class _GatedClient(module.CopilotClient):  # type: ignore[name-defined, misc]
        async def create_session(self, **kwargs: Any) -> Any:
            create_entered.set()
            await create_release.wait()
            return await super().create_session(**kwargs)

    monkeypatch.setattr(module, "CopilotClient", _GatedClient)
    ex = CopilotExecutor(github_token="gho_x")

    async def run() -> list[Any]:
        return [e async for e in ex.run_turn([_user("hi")], [], "SYS")]

    turn = asyncio.create_task(run())
    await asyncio.wait_for(create_entered.wait(), timeout=10)
    assert await ex.interrupt_session("conv1") is True
    create_release.set()
    assert await asyncio.wait_for(turn, timeout=10) == []
    assert state["sent"] == []
    await ex.close()
    assert state["session_closed"] == 1 and state["client_closed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("start_fails", [False, True])
async def test_interrupt_during_client_start_keeps_replacement_session(
    monkeypatch: pytest.MonkeyPatch, start_fails: bool
) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    module = sys.modules["copilot"]
    start_entered = asyncio.Event()
    start_release = asyncio.Event()
    gated: list[bool] = []

    class _GatedClient(module.CopilotClient):  # type: ignore[name-defined, misc]
        async def start(self) -> None:
            if not gated:
                gated.append(True)
                start_entered.set()
                await start_release.wait()
                if start_fails:
                    raise RuntimeError("start blew up")
            await super().start()

    monkeypatch.setattr(module, "CopilotClient", _GatedClient)
    ex = CopilotExecutor(github_token="gho_x")

    async def run() -> list[Any]:
        return [e async for e in ex.run_turn([_user("hi")], [], "SYS")]

    first = asyncio.create_task(run())
    await asyncio.wait_for(start_entered.wait(), timeout=10)
    assert await ex.interrupt_session("conv1") is True
    second = await run()
    assert isinstance(second[-1], TurnComplete)
    replacement = ex._session_states["conv1"]
    closed_before = state["client_closed"]
    start_release.set()
    assert await asyncio.wait_for(first, timeout=10) == []
    assert len(state["create_kwargs"]) == 1  # interrupted startup never created a session
    assert state["client_closed"] == closed_before + 1  # the interrupted client was stopped
    assert ex._session_states["conv1"] is replacement and replacement.session is not None
    await ex.close()


# ---------------------------------------------------------------------------
# Session restart triggers (tool set + model), beyond the system-prompt case.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_restart_on_tools_change(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content="one")], [_ev("ASSISTANT_MESSAGE", content="two")]],
    )
    ex = CopilotExecutor(github_token="gho_x")
    tools_a = [
        {"name": "alpha", "description": "", "parameters": {"type": "object", "properties": {}}}
    ]
    tools_b = [
        {"name": "beta", "description": "", "parameters": {"type": "object", "properties": {}}}
    ]
    _ = [e async for e in ex.run_turn([_user("first")], tools_a, "SYS")]
    _ = [e async for e in ex.run_turn([_user("second")], tools_b, "SYS")]
    # Tool set changed → fresh session, old client stopped (so removed tools
    # can't stay callable and new tools aren't missing).
    assert len(state["create_kwargs"]) == 2
    assert state["client_closed"] >= 1
    await ex.close()


@pytest.mark.asyncio
async def test_session_restart_on_model_change(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content="one")], [_ev("ASSISTANT_MESSAGE", content="two")]],
    )
    ex = CopilotExecutor(github_token="gho_x")
    _ = [
        e
        async for e in ex.run_turn(
            [_user("first")], [], "SYS", ExecutorConfig(model="claude-haiku-4.5")
        )
    ]
    _ = [
        e
        async for e in ex.run_turn(
            [_user("second")], [], "SYS", ExecutorConfig(model="gpt-5-mini")
        )
    ]
    assert len(state["create_kwargs"]) == 2
    assert state["create_kwargs"][0]["model"] == "claude-haiku-4.5"
    assert state["create_kwargs"][1]["model"] == "gpt-5-mini"
    await ex.close()


# ---------------------------------------------------------------------------
# Mid-turn send_and_wait failure: retryable + session dropped, then recovers.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_and_wait_failure_is_retryable_and_recreates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content="recovered")]],
        send_exc=RuntimeError("turn wedged"),
    )
    ex = CopilotExecutor(github_token="gho_x")
    first = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    errors = [e for e in first if isinstance(e, ExecutorError)]
    assert errors and "copilot-sdk turn failed: turn wedged" in errors[0].message
    assert errors[0].retryable is True
    assert state["client_closed"] >= 1  # the failed turn dropped the session
    # Next turn re-creates the session (the dropped one is gone) and succeeds.
    second = [e async for e in ex.run_turn([_user("again")], [], "SYS")]
    completes = [e for e in second if isinstance(e, TurnComplete)]
    assert completes and completes[0].response == "recovered"
    assert len(state["create_kwargs"]) == 2
    await ex.close()


# ---------------------------------------------------------------------------
# TOOL_EXECUTION_COMPLETE: SDK wire-shape unwrapping + status classification.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_complete_result_unwrapped_from_sdk_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The SDK wraps a tool result as {"content": ..., "detailedContent": ...};
    # the executor carries the bare content, not the wrapper dict.
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("TOOL_EXECUTION_START", toolName="sys_x", toolCallId="c1"),
                _ev(
                    "TOOL_EXECUTION_COMPLETE",
                    toolCallId="c1",
                    success=True,
                    result={"content": "the answer is 42", "detailedContent": "the answer is 42"},
                ),
                _ev("ASSISTANT_MESSAGE", content="ok"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    comps = [e for e in events if isinstance(e, ToolCallComplete)]
    assert comps and comps[0].status == ToolCallStatus.SUCCESS
    assert comps[0].result == "the answer is 42"
    await ex.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,expected",
    [
        ({"blocked": True, "reason": "policy"}, ToolCallStatus.BLOCKED),
        ({"cancelled": True}, ToolCallStatus.CANCELLED),
    ],
)
async def test_tool_complete_blocked_and_cancelled_classification(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, Any], expected: ToolCallStatus
) -> None:
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("TOOL_EXECUTION_START", toolName="sys_x", toolCallId="c1"),
                _ev("TOOL_EXECUTION_COMPLETE", toolCallId="c1", success=True, result=result),
                _ev("ASSISTANT_MESSAGE", content="ok"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    comps = [e for e in events if isinstance(e, ToolCallComplete)]
    assert comps and comps[0].status == expected
    await ex.close()


# ---------------------------------------------------------------------------
# Lifecycle + edge branches: interrupt, empty prompt, no-executor, formatting.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interrupt_session_drops_and_recreates(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content="one")], [_ev("ASSISTANT_MESSAGE", content="two")]],
    )
    ex = CopilotExecutor(github_token="gho_x")
    assert await ex.interrupt_session("unknown") is False  # no live session
    _ = [e async for e in ex.run_turn([_user("first")], [], "SYS")]
    assert await ex.interrupt_session("conv1") is True
    assert state["aborted"] == 1  # SDK abort issued before teardown
    assert state["session_closed"] >= 1  # session disconnected
    assert state["client_closed"] >= 1
    _ = [e async for e in ex.run_turn([_user("second")], [], "SYS")]
    assert len(state["create_kwargs"]) == 2  # session re-created after interrupt
    await ex.close()


@pytest.mark.asyncio
async def test_interrupt_aborts_then_drops_even_when_abort_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failing abort must NOT prevent the session teardown: interrupt still
    # drops the session and the next turn rebuilds a fresh one.
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content="one")], [_ev("ASSISTANT_MESSAGE", content="two")]],
    )
    ex = CopilotExecutor(github_token="gho_x")
    _ = [e async for e in ex.run_turn([_user("first")], [], "SYS")]
    sess = ex._session_states["conv1"].session

    async def _boom() -> None:
        raise RuntimeError("abort boom")

    monkeypatch.setattr(sess, "abort", _boom)
    assert await ex.interrupt_session("conv1") is True
    assert state["client_closed"] >= 1
    _ = [e async for e in ex.run_turn([_user("second")], [], "SYS")]
    assert len(state["create_kwargs"]) == 2  # fresh session next turn
    await ex.close()


@pytest.mark.asyncio
async def test_empty_prompt_completes_without_send(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="unused")]])
    ex = CopilotExecutor(github_token="gho_x")
    msgs: list[Message] = [{"role": "user", "content": "", "session_id": "conv1"}]
    events = [e async for e in ex.run_turn(msgs, [], "SYS")]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert len(completes) == 1 and completes[0].response is None
    assert state["sent"] == []  # nothing sent for an empty prompt
    await ex.close()


@pytest.mark.asyncio
async def test_bridged_tool_handler_no_executor_wired(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="fixture-token")  # _tool_executor stays None
    handler = ex._make_handler("sys_x")
    result = await handler(types.SimpleNamespace(arguments={}, tool_call_id="c"))
    assert result.result_type == "failure"
    assert "no tool executor wired" in result.error


@pytest.mark.asyncio
async def test_paragraph_break_between_pre_and_post_tool_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre-tool narration, a tool call, then post-tool narration must not render
    # run-on: a paragraph break is inserted between the two text segments.
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="before"),
                _ev("TOOL_EXECUTION_START", toolName="sys_x", toolCallId="c1"),
                _ev("TOOL_EXECUTION_COMPLETE", toolCallId="c1", success=True, result="done"),
                _ev("ASSISTANT_MESSAGE_DELTA", deltaContent="after"),
                _ev("ASSISTANT_MESSAGE", content="before\n\nafter"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("go")], [], "SYS")]
    text = "".join(e.text for e in events if isinstance(e, TextChunk))
    assert text == "before\n\nafter"
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert completes and completes[0].response == "before\n\nafter"
    await ex.close()


@pytest.mark.asyncio
async def test_run_turn_usage_accumulates_cache_read_write_through_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two ASSISTANT_USAGE events (one per model call) accumulate end-to-end,
    # including cacheReadTokens / cacheWriteTokens, and total_tokens excludes
    # the cache counts.
    _install_fake_copilot(
        monkeypatch,
        [
            [
                _ev(
                    "ASSISTANT_USAGE",
                    model="claude-haiku-4.5",
                    inputTokens=10,
                    outputTokens=2,
                    cacheReadTokens=5,
                    cacheWriteTokens=8,
                ),
                _ev("ASSISTANT_USAGE", inputTokens=3, outputTokens=1, cacheReadTokens=4),
                _ev("ASSISTANT_MESSAGE", content="ok"),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_x")
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    completes = [e for e in events if isinstance(e, TurnComplete)]
    assert completes and completes[0].usage == {
        "input_tokens": 13,
        "output_tokens": 3,
        "cache_read_input_tokens": 9,
        "cache_creation_input_tokens": 8,
        "total_tokens": 16,
    }
    await ex.close()


_GATEWAY_HOST = "https://workspace.example.com"


def _gateway(tmp_path: Any, refresh_interval_s: float = 900.0) -> CopilotGatewayConfig:
    """A gateway whose token command prints the next numbered fixture token."""
    counter = tmp_path / "mint-count"
    command = (
        f"n=$(( $(cat {counter} 2>/dev/null || echo 0) + 1 )); echo $n > {counter}; "
        'printf "fixture-bearer-%s" "$n"'
    )
    return CopilotGatewayConfig(
        host=_GATEWAY_HOST, auth_command=command, refresh_interval_s=refresh_interval_s
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (
            "databricks-claude-sonnet-4-6",
            {"type": "anthropic", "base_url": f"{_GATEWAY_HOST}/ai-gateway/anthropic"},
        ),
        (
            "databricks-gpt-5-5",
            {
                "type": "openai",
                "wire_api": "responses",
                "base_url": f"{_GATEWAY_HOST}/ai-gateway/codex/v1",
            },
        ),
        (
            "databricks-meta-llama-3-3-70b-instruct",
            {
                "type": "openai",
                "wire_api": "completions",
                "base_url": f"{_GATEWAY_HOST}/ai-gateway/mlflow/v1",
            },
        ),
    ],
)
def test_gateway_provider_config_routes_model_family_to_surface(
    model: str, expected: dict[str, str]
) -> None:
    gateway = CopilotGatewayConfig(host=_GATEWAY_HOST, auth_command="unused")
    provider = gateway_provider_config(gateway, model, "fixture-bearer")
    assert {key: provider[key] for key in expected} == expected
    assert provider["bearer_token"] == "fixture-bearer"
    headers = provider["headers"]
    assert isinstance(headers, dict)
    assert headers["Databricks-Custom-Coding-Agent"] == "copilot"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix", ["databricks/", "Databricks/", "DATABRICKS/"], ids=["lower", "mixed", "upper"]
)
async def test_gateway_session_uses_byok_provider_without_github_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, prefix: str
) -> None:
    def _no_github_lookup(host: str | None = None) -> str:
        raise AssertionError("gateway mode must not resolve a GitHub token")

    monkeypatch.setattr(copilot_executor, "_ambient_github_token", _no_github_lookup)
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    ex = CopilotExecutor(model=f"{prefix}databricks-claude-sonnet-4-6", gateway=_gateway(tmp_path))
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    assert [e for e in events if isinstance(e, TurnComplete)]
    client_kwargs = state["client_kwargs"][0]
    assert client_kwargs["github"] == {"use_logged_in_user": False}
    assert "token" not in client_kwargs["github"]
    create_kwargs = state["create_kwargs"][0]
    # The ``databricks/`` route prefix is dropped; the endpoint name is kept.
    assert create_kwargs["model"] == "databricks-claude-sonnet-4-6"
    assert create_kwargs["github"] == {"capi": {"enabled": False}}
    inference = create_kwargs["inference"]
    assert inference["default_provider"] == "databricks"
    assert inference["models"] == [
        {"id": "databricks-claude-sonnet-4-6", "provider": "databricks"}
    ]
    [provider] = inference["providers"]
    assert provider["name"] == "databricks"
    assert provider["type"] == "anthropic"
    assert provider["bearer_token"] == "fixture-bearer-1"
    await ex.close()


@pytest.mark.asyncio
async def test_gateway_token_refresh_resumes_same_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content="one")], [_ev("ASSISTANT_MESSAGE", content="two")]],
    )
    ex = CopilotExecutor(model="databricks-gpt-5-5", gateway=_gateway(tmp_path))
    _ = [e async for e in ex.run_turn([_user("first")], [], "SYS")]
    assert state["resume_calls"] == []
    session_state = ex._session_states["conv1"]
    original_session_id = session_state.session.session_id
    assert session_state.token_minted_at is not None
    # Age the bearer past its refresh interval.
    session_state.token_minted_at -= 901
    events = [e async for e in ex.run_turn([_user("second")], [], "SYS")]
    assert not [e for e in events if isinstance(e, ExecutorError)]
    assert [e.response for e in events if isinstance(e, TurnComplete)] == ["two"]
    assert len(state["create_kwargs"]) == 1
    [(resumed_id, resume_kwargs)] = state["resume_calls"]
    assert resumed_id == original_session_id
    assert resume_kwargs["github"] == {"capi": {"enabled": False}}
    inference = resume_kwargs["inference"]
    assert inference["default_provider"] == "databricks"
    assert inference["models"] == [{"id": "databricks-gpt-5-5", "provider": "databricks"}]
    [provider] = inference["providers"]
    assert provider["name"] == "databricks"
    assert provider["bearer_token"] == "fixture-bearer-2"
    assert provider["wire_api"] == "responses"
    assert resume_kwargs["model"] == "databricks-gpt-5-5"
    await ex.close()


@pytest.mark.asyncio
async def test_gateway_token_refresh_failure_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="one")]])
    marker = tmp_path / "minted"
    gateway = CopilotGatewayConfig(
        host=_GATEWAY_HOST,
        auth_command=f"test ! -e {marker} && touch {marker} && printf fixture-bearer",
    )
    ex = CopilotExecutor(model="databricks-gpt-5-5", gateway=gateway)
    _ = [e async for e in ex.run_turn([_user("first")], [], "SYS")]
    ex._session_states["conv1"].token_minted_at -= 901
    events = [e async for e in ex.run_turn([_user("second")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "fixture-bearer" not in errors[0].message
    assert state["resume_calls"] == []
    await ex.close()


def test_gateway_session_options_match_the_installed_sdk() -> None:
    """The fake client accepts anything, so check the real SDK 2 signatures and TypedDicts."""
    copilot_module = pytest.importorskip("copilot")
    provider_keys = (
        copilot_module.NamedProviderConfig.__required_keys__
        | copilot_module.NamedProviderConfig.__optional_keys__
    )
    gateway = CopilotGatewayConfig(host=_GATEWAY_HOST, auth_command="true")
    for model in ("databricks-claude-sonnet-4-6", "databricks-gpt-5-5", "databricks-llama-4"):
        assert set(gateway_provider_config(gateway, model, "bearer")) <= provider_keys
    session_keys = {
        "model",
        "system_message",
        "working_directory",
        "permissions",
        "events",
        "tools",
        "inference",
        "github",
    }
    for method in (
        copilot_module.CopilotClient.create_session,
        copilot_module.CopilotClient.resume_session,
    ):
        assert session_keys <= set(inspect.signature(method).parameters)
    client_keys = {"mode", "runtime", "github", "observability"}
    assert client_keys <= set(inspect.signature(copilot_module.CopilotClient).parameters)
    assert "use_logged_in_user" in copilot_module.ClientGitHubOptions.__optional_keys__
    assert "capi" in copilot_module.SessionGitHubOptions.__optional_keys__
    assert {"providers", "models", "default_provider", "reasoning_effort"} <= (
        copilot_module.SessionInferenceOptions.__optional_keys__
    )


@pytest.mark.asyncio
async def test_gateway_without_model_fails_with_guidance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    state = _install_fake_copilot(monkeypatch)
    ex = CopilotExecutor(gateway=_gateway(tmp_path))
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "needs a model" in errors[0].message
    assert state["create_kwargs"] == []
    await ex.close()


@pytest.mark.asyncio
async def test_gateway_token_command_failure_is_reported_without_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(monkeypatch)
    gateway = CopilotGatewayConfig(
        host=_GATEWAY_HOST, auth_command="echo partial-secret-output; exit 1"
    )
    ex = CopilotExecutor(model="databricks-gpt-5-5", gateway=gateway)
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "databricks auth login" in errors[0].message
    assert "partial-secret-output" not in errors[0].message
    assert state["create_kwargs"] == []
    await ex.close()


@pytest.mark.asyncio
async def test_compatible_provider_session_uses_byok_without_github_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_github_lookup(host: str | None = None) -> str:
        raise AssertionError("provider mode must not resolve a GitHub token")

    monkeypatch.setattr(copilot_executor, "_ambient_github_token", _no_github_lookup)
    state = _install_fake_copilot(monkeypatch, [[_ev("ASSISTANT_MESSAGE", content="ok")]])
    provider = CopilotProviderConfig(
        type="openai",
        base_url="https://llm.example.com/v1",
        auth_command="printf fixture-key",
        wire_api="responses",
    )
    # Not a Copilot catalog id, and kept as is: the provider serves it.
    ex = CopilotExecutor(model="databricks-claude-sonnet-4-6", provider=provider)
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    assert [e for e in events if isinstance(e, TurnComplete)]
    client_kwargs = state["client_kwargs"][0]
    assert client_kwargs["github"] == {"use_logged_in_user": False}
    create_kwargs = state["create_kwargs"][0]
    assert create_kwargs["model"] == "databricks-claude-sonnet-4-6"
    assert create_kwargs["github"] == {"capi": {"enabled": False}}
    assert create_kwargs["inference"]["default_provider"] == "compatible"
    [named_provider] = create_kwargs["inference"]["providers"]
    assert named_provider == {
        "name": "compatible",
        "type": "openai",
        "base_url": "https://llm.example.com/v1",
        "bearer_token": "fixture-key",
        "wire_api": "responses",
    }
    await ex.close()


@pytest.mark.asyncio
async def test_compatible_provider_resumes_only_when_the_bearer_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    state = _install_fake_copilot(
        monkeypatch,
        [[_ev("ASSISTANT_MESSAGE", content=text)] for text in ("one", "two", "three")],
    )
    key_file = tmp_path / "key"
    key_file.write_text("fixture-key-1")
    provider = CopilotProviderConfig(
        type="openai",
        base_url="https://llm.example.com/v1",
        auth_command=f"cat {shlex.quote(str(key_file))}",
    )
    ex = CopilotExecutor(model="gpt-5-5", provider=provider)

    async def reply(text: str) -> str | None:
        events = [e async for e in ex.run_turn([_user(text)], [], "SYS")]
        assert not [e for e in events if isinstance(e, ExecutorError)]
        [turn] = [e for e in events if isinstance(e, TurnComplete)]
        return turn.response

    assert await reply("first") == "one"
    session_state = ex._session_states["conv1"]
    session_id = session_state.session.session_id
    # Same key after the interval: no resume.
    session_state.token_minted_at -= provider.refresh_interval_s + 1
    assert await reply("second") == "two"
    assert state["resume_calls"] == []
    # Rotated key after the interval: resume with the new bearer.
    key_file.write_text("fixture-key-2")
    session_state.token_minted_at -= provider.refresh_interval_s + 1
    assert await reply("third") == "three"
    [(resumed_id, resume_kwargs)] = state["resume_calls"]
    assert resume_kwargs["inference"]["providers"][0]["bearer_token"] == "fixture-key-2"
    # The conversation continues on the same SDK session identity.
    assert resumed_id == session_id
    assert len(state["create_kwargs"]) == 1
    await ex.close()


@pytest.mark.asyncio
async def test_compatible_provider_token_failure_names_the_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_copilot(monkeypatch)
    provider = CopilotProviderConfig(
        type="anthropic",
        base_url="https://llm.example.com",
        auth_command="echo partial-secret-output; exit 1",
    )
    ex = CopilotExecutor(model="claude-sonnet-4-6", provider=provider)
    events = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    errors = [e for e in events if isinstance(e, ExecutorError)]
    assert errors and "Copilot model provider" in errors[0].message
    assert "partial-secret-output" not in errors[0].message
    assert state["create_kwargs"] == []
    await ex.close()


def test_compatible_provider_config_matches_the_installed_sdk() -> None:
    session_module = pytest.importorskip("copilot")
    provider_keys = (
        session_module.NamedProviderConfig.__required_keys__
        | session_module.NamedProviderConfig.__optional_keys__
    )
    provider = CopilotProviderConfig(
        type="openai",
        base_url="https://llm.example.com/v1",
        auth_command="true",
        wire_api="completions",
    )
    assert set(provider.provider_config("bearer")) <= provider_keys
    anthropic = CopilotProviderConfig(
        type="anthropic", base_url="https://llm.example.com", auth_command="true"
    )
    assert set(anthropic.provider_config("bearer")) <= provider_keys


def test_anthropic_provider_sends_the_key_in_both_auth_headers() -> None:
    provider = CopilotProviderConfig(
        type="anthropic", base_url="https://llm.example.com", auth_command="true"
    )
    # Anthropic's API reads x-api-key (the SDK's api_key); gateways read the bearer.
    assert provider.provider_config("fixture-key") == {
        "type": "anthropic",
        "base_url": "https://llm.example.com",
        "api_key": "fixture-key",
        "headers": {"Authorization": "Bearer fixture-key"},
    }


def test_executor_rejects_gateway_and_provider_together(tmp_path: Any) -> None:
    provider = CopilotProviderConfig(
        type="openai", base_url="https://x.example", auth_command="true"
    )
    with pytest.raises(ValueError, match="not both"):
        CopilotExecutor(gateway=_gateway(tmp_path), provider=provider)


@pytest.mark.asyncio
async def test_native_permission_policy_normalizes_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_fake_copilot(monkeypatch)
    executor = CopilotExecutor(cwd=str(tmp_path), github_token="test-token")
    seen = []
    approvals = []

    async def evaluate(phase: str, event: dict[str, Any]) -> Any:
        seen.append((phase, event))
        args = event["arguments"]
        deny = args.get("command") == "echo blocked" or args.get("path") == "blocked.txt"
        return _verdict("POLICY_ACTION_DENY" if deny else "POLICY_ACTION_ALLOW")

    async def approve(name: str, args: dict[str, Any]) -> bool:
        approvals.append((name, args))
        return True

    executor._policy_evaluator = evaluate
    executor._elicitation_handler = approve
    blocked_path = str(tmp_path / "blocked.txt")
    requests = [
        _perm_request("shell", fullCommandText="echo blocked"),
        _perm_request("write", fileName=blocked_path),
        _perm_request("shell", fullCommandText="echo allowed"),
        _perm_request("write", fileName=str(tmp_path / "allowed.txt")),
        _perm_request("read", fileName=str(tmp_path / "readme.txt")),
    ]
    decisions = [await executor._on_permission_request(request, {}) for request in requests]
    assert [decision.kind for decision in decisions] == [
        "reject",
        "reject",
        "approve-once",
        "approve-once",
        "approve-once",
    ]
    assert all(phase == "PHASE_TOOL_CALL" for phase, _ in seen)
    assert seen[0][1]["arguments"]["command"] == "echo blocked"
    assert seen[0][1]["arguments"]["fullCommandText"] == "echo blocked"
    assert seen[1][1]["arguments"]["path"] == "blocked.txt"
    assert seen[1][1]["arguments"]["fileName"] == blocked_path
    assert [name for name, _ in approvals] == ["shell", "write", "read"]
    assert approvals[1][1]["path"] == "allowed.txt"
    assert "path" not in approvals[2][1]


@pytest.mark.asyncio
async def test_native_write_path_normalization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_fake_copilot(monkeypatch)
    root = tmp_path / "worktree"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    executor = CopilotExecutor(cwd=str(root), github_token="test-token")
    seen = []

    async def evaluate(phase: str, event: dict[str, Any]) -> Any:
        seen.append(event["arguments"]["path"])
        return _verdict("POLICY_ACTION_ALLOW")

    executor._policy_evaluator = evaluate
    cases = [
        (str(outside / "absolute.txt"), str(outside / "absolute.txt")),
        ("../outside.txt", str(tmp_path / "outside.txt")),
        (str(root / "link" / "target.txt"), str(outside / "target.txt")),
        ("new-dir/nested/target.txt", "new-dir/nested/target.txt"),
        (str(root / "new-dir" / "abs.txt"), "new-dir/abs.txt"),
    ]
    for path, expected in cases:
        decision = await executor._on_permission_request(_perm_request("write", fileName=path), {})
        assert decision.kind == "approve-once"
        assert seen[-1] == expected


@pytest.mark.asyncio
async def test_invalid_native_requests_rejected_before_policy_and_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_fake_copilot(monkeypatch)
    (tmp_path / "loop").symlink_to("loop")
    executor = CopilotExecutor(cwd=str(tmp_path), github_token="test-token")
    calls = []

    async def evaluate(phase: str, event: dict[str, Any]) -> Any:
        calls.append("policy")
        return _verdict("POLICY_ACTION_ALLOW")

    async def approve(name: str, args: dict[str, Any]) -> bool:
        calls.append("approval")
        return True

    executor._policy_evaluator = evaluate
    executor._elicitation_handler = approve
    requests = [
        _perm_request("shell"),
        _perm_request("write"),
        *[
            _perm_request("write", fileName=path)
            for path in (
                str(tmp_path / "loop" / "target.txt"),
                "~/target.txt",
                "dir\\target.txt",
                "  ",
            )
        ],
    ]
    for request in requests:
        decision = await executor._on_permission_request(request, {})
        assert decision.kind == "reject"
    assert calls == []
