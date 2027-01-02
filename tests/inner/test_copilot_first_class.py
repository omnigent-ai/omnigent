"""Tests for Copilot SDK 2.0.15 first-class Omnigent harness capabilities."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from omnigent.harness_capabilities import (
    Elicitation,
    ForkHistory,
    Resume,
)
from omnigent.harness_plugins import harness_capabilities
from omnigent.inner import copilot_harness as ch
from omnigent.inner.copilot_executor import (
    CopilotByokProviderConfig,
    CopilotEntraConfig,
    CopilotExecutor,
    _encode_tool_result,
    _extract_attachments_from_content,
    _permission_policy_input,
    _PermissionPolicyInputError,
)
from omnigent.inner.executor import (
    CompactionComplete,
    CompactionStarted,
    ExecutorConfig,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from omnigent.server.schemas import ElicitationResult


class _FakeEvent:
    def __init__(
        self,
        event_type: str,
        data: dict[str, Any] | None = None,
        *,
        agent_id: str | None = None,
    ) -> None:
        self.type = event_type
        self._data = data or {}
        self.agent_id = agent_id

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"type": self.type, "data": dict(self._data)}
        if self.agent_id is not None:
            payload["agentId"] = self.agent_id
        return payload


class _Verdict:
    def __init__(self, action: str, reason: str = "") -> None:
        self.action = action
        self.reason = reason


def _user(text: Any, session_id: str = "conv-1") -> dict[str, Any]:
    return {"role": "user", "content": text, "session_id": session_id}


def _install_rich_fake_copilot(
    monkeypatch: pytest.MonkeyPatch,
    turn_scripts: list[list[tuple[Any, ...]]] | None = None,
    *,
    switch_model_exc: Exception | None = None,
    switch_model_result: Any = None,
    resume_exc: Exception | None = None,
    compact_result: Any = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "client_kwargs": [],
        "create_kwargs": [],
        "resume_calls": [],
        "send_and_wait_calls": [],
        "send_calls": [],
        "switch_model_calls": [],
        "compact_calls": [],
        "turn_scripts": list(turn_scripts or []),
        "client_closed": 0,
        "session_closed": 0,
    }

    class _FakeHistoryApi:
        async def compact(self, params: Any = None) -> Any:
            state["compact_calls"].append(params)
            if compact_result is not None:
                return compact_result
            return types.SimpleNamespace(
                success=True,
                messages_removed=4,
                tokens_removed=1500,
                summary_content="compacted summary",
                context_window=types.SimpleNamespace(
                    current_tokens=512,
                    messages_length=2,
                    token_limit=128_000,
                ),
            )

    class _FakeSession:
        def __init__(self, session_id: str) -> None:
            self.session_id = session_id
            self._handlers: list[Any] = []
            self.rpc = types.SimpleNamespace(history=_FakeHistoryApi())

        def on(self, handler: Any) -> Any:
            self._handlers.append(handler)

            def _unsub() -> None:
                if handler in self._handlers:
                    self._handlers.remove(handler)

            return _unsub

        async def send_and_wait(
            self,
            prompt: str,
            *,
            timeout: float = 60.0,
            attachments: list[dict[str, Any]] | None = None,
        ) -> Any:
            state["send_and_wait_calls"].append(
                {"prompt": prompt, "timeout": timeout, "attachments": attachments}
            )
            await asyncio.sleep(0)
            script = state["turn_scripts"].pop(0) if state["turn_scripts"] else []
            final = None
            for item in script:
                if len(item) == 3:
                    etype, data, agent_id = item
                else:
                    etype, data = item
                    agent_id = None
                ev = _FakeEvent(etype, data, agent_id=agent_id)
                for h in list(self._handlers):
                    h(ev)
                if etype.endswith("ASSISTANT_MESSAGE") and agent_id is None:
                    final = ev
            return final

        async def send(
            self,
            prompt: str,
            *,
            mode: str | None = None,
            attachments: list[dict[str, Any]] | None = None,
        ) -> str:
            state["send_calls"].append(
                {"prompt": prompt, "mode": mode, "attachments": attachments}
            )
            return "msg-1"

        async def switch_model(
            self,
            model: str,
            *,
            reasoning_effort: str | None = None,
        ) -> Any:
            state["switch_model_calls"].append(
                {"model": model, "reasoning_effort": reasoning_effort}
            )
            if switch_model_exc is not None:
                raise switch_model_exc
            if switch_model_result is not None:
                return switch_model_result
            return types.SimpleNamespace(
                status="applied",
                deferred=False,
                confirmation=None,
                model_id=model,
            )

        async def abort(self) -> None:
            return None

        async def disconnect(self) -> None:
            state["session_closed"] += 1

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            state["client_kwargs"].append(kwargs)

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            state["client_closed"] += 1

        async def create_session(self, **kwargs: Any) -> _FakeSession:
            state["create_kwargs"].append(kwargs)
            return _FakeSession(f"sdk-created-{len(state['create_kwargs'])}")

        async def resume_session(self, session_id: str, **kwargs: Any) -> _FakeSession:
            state["resume_calls"].append((session_id, kwargs))
            if resume_exc is not None:
                raise resume_exc
            return _FakeSession(session_id)

    class _RuntimeConnection:
        @staticmethod
        def for_spawned_stdio(**kwargs: Any) -> dict[str, Any]:
            return {"transport": "spawned_stdio", **kwargs}

    class _Tool:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    class _ToolResult:
        def __init__(
            self,
            text_result_for_llm: str = "",
            result_type: str = "success",
            error: str | None = None,
            binary_results_for_llm: list[Any] | None = None,
        ) -> None:
            self.text_result_for_llm = text_result_for_llm
            self.result_type = result_type
            self.error = error
            self.binary_results_for_llm = binary_results_for_llm

    class _ToolBinaryResult:
        def __init__(
            self,
            data: str,
            mime_type: str,
            type: str,
            description: str,
        ) -> None:
            self.data = data
            self.mime_type = mime_type
            self.type = type
            self.description = description

    class _EntraAuthConfig:
        def __init__(
            self,
            client_id: str,
            mats_app_name: str | None = None,
            one_auth_application_id: str | None = None,
        ) -> None:
            self.client_id = client_id
            self.mats_app_name = mats_app_name
            self.one_auth_application_id = one_auth_application_id

    class _ApproveOnce:
        kind = "approve-once"

        def __init__(self, approved_interactively: bool | None = None) -> None:
            self.approved_interactively = approved_interactively

    class _ApproveForSession:
        kind = "approve-for-session"

    class _Reject:
        kind = "reject"

        def __init__(self, feedback: str | None = None) -> None:
            self.feedback = feedback

    class _CompactRequest:
        def __init__(
            self,
            custom_instructions: str | None = None,
            token_limit: int | None = None,
        ) -> None:
            self.custom_instructions = custom_instructions
            self.token_limit = token_limit

    mod = types.ModuleType("copilot")
    mod.CopilotClient = _FakeClient  # type: ignore[attr-defined]
    mod.RuntimeConnection = _RuntimeConnection  # type: ignore[attr-defined]
    mod.Tool = _Tool  # type: ignore[attr-defined]
    mod.ToolResult = _ToolResult  # type: ignore[attr-defined]
    mod.ToolBinaryResult = _ToolBinaryResult  # type: ignore[attr-defined]
    mod.EntraAuthConfig = _EntraAuthConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", mod)

    rpc_mod = types.ModuleType("copilot.rpc")
    rpc_mod.PermissionDecisionApproveOnce = _ApproveOnce  # type: ignore[attr-defined]
    rpc_mod.PermissionDecisionApproveForSession = _ApproveForSession  # type: ignore[attr-defined]
    rpc_mod.PermissionDecisionReject = _Reject  # type: ignore[attr-defined]
    rpc_mod.SessionHistoryCompactRequest = _CompactRequest  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot.rpc", rpc_mod)
    return state


# ---------------------------------------------------------------------------
# 1. Declarative capabilities
# ---------------------------------------------------------------------------


def test_copilot_declarative_capabilities_match_first_class_features() -> None:
    caps = harness_capabilities()["copilot"]
    assert caps.elicitation is Elicitation.SSE_PERMISSION
    assert caps.resume is Resume.WARM_REATTACH
    assert caps.subagents is True
    assert caps.steering is True
    assert caps.live_queue is True
    assert caps.images is True
    assert caps.compaction is True
    assert caps.fork_history is ForkHistory.PREAMBLE
    assert caps.workspace_file_mentions is True
    assert caps.shell_tool_name == "bash"
    assert caps.shell_tool_prompt is not None
    assert "omnigent-bench-ok" in caps.shell_tool_prompt


# ---------------------------------------------------------------------------
# 2. User input, PHASE_TOOL_RESULT policy, and session-scoped approval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_on_user_input_request_bridges_form_and_headless_fallback() -> None:
    ex = CopilotExecutor(github_token="gho_test")

    # Headless fallback returns safe empty answer without crashing.
    headless = await ex._on_user_input_request(
        {"question": "Pick an env", "choices": ["staging", "prod"], "allowFreeform": False},
        {"session_id": "s1"},
    )
    assert headless == {"answer": "", "wasFreeform": True}

    # Wired form elicitation returns chosen option with wasFreeform=False.
    async def form_handler(elicit_id: str, params: Any) -> ElicitationResult:
        assert elicit_id.startswith("elicit_")
        assert params.message == "Pick an env"
        assert params.requestedSchema["properties"]["answer"]["enum"] == ["staging", "prod"]
        return ElicitationResult(action="accept", content={"answer": "staging"})

    ex._form_elicitation_handler = form_handler
    picked = await ex._on_user_input_request(
        {"question": "Pick an env", "choices": ["staging", "prod"], "allowFreeform": False},
        {"session_id": "s1"},
    )
    assert picked == {"answer": "staging", "wasFreeform": False}

    # Freeform answer marks wasFreeform=True.
    async def freeform_handler(_elicit_id: str, _params: Any) -> ElicitationResult:
        return ElicitationResult(action="accept", content={"answer": "custom-env"})

    ex._form_elicitation_handler = freeform_handler
    freeform = await ex._on_user_input_request(
        {"question": "Pick an env", "choices": ["staging", "prod"], "allowFreeform": True},
        {"session_id": "s1"},
    )
    assert freeform == {"answer": "custom-env", "wasFreeform": True}


@pytest.mark.asyncio
async def test_permission_request_supports_approve_for_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_test")
    req = types.SimpleNamespace(
        kind="shell",
        tool_name=None,
        to_dict=lambda: {"fullCommandText": "echo hi"},
    )

    # Multi-choice handler selecting "Approve for session".
    async def choice_handler(_name: str, _args: dict[str, object], options: Any) -> str:
        assert "Approve for session" in options
        return "Approve for session"

    ex._elicitation_choice_handler = choice_handler
    decision = await ex._on_permission_request(req, {})  # type: ignore[arg-type]
    assert decision.kind == "approve-for-session"

    # Binary handler returning "session" string also yields ApproveForSession.
    ex._elicitation_choice_handler = None

    async def legacy_session_handler(_name: str, _args: dict[str, object]) -> str:
        return "session"

    ex._elicitation_handler = legacy_session_handler
    decision2 = await ex._on_permission_request(req, {})  # type: ignore[arg-type]
    assert decision2.kind == "approve-for-session"


@pytest.mark.asyncio
async def test_on_post_tool_use_evaluates_phase_tool_result_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_test")
    seen: list[tuple[str, dict[str, object]]] = []

    async def deny_secret(phase: str, data: dict[str, object]) -> _Verdict:
        seen.append((phase, data))
        if phase == "PHASE_TOOL_RESULT" and "SECRET" in str(data.get("result")):
            return _Verdict("POLICY_ACTION_DENY", "secret redacted")
        return _Verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = deny_secret
    blocked = await ex._on_post_tool_use(
        {
            "toolName": "view",
            "toolArgs": {"path": "env.txt"},
            "toolResult": "TOKEN=SECRET",
            "toolCallId": "tc-1",
        },
        {"session_id": "s1"},
    )
    assert blocked is not None
    assert blocked["suppressOutput"] is True
    assert blocked["modifiedResult"].result_type == "denied"
    assert "secret redacted" in blocked["modifiedResult"].text_result_for_llm
    assert seen[0][0] == "PHASE_TOOL_RESULT"

    allowed = await ex._on_post_tool_use(
        {"toolName": "view", "toolArgs": {}, "toolResult": "public", "toolCallId": "tc-2"},
        {"session_id": "s1"},
    )
    assert allowed is None


@pytest.mark.asyncio
async def test_tool_execution_complete_enforces_phase_tool_result_when_hook_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(
        monkeypatch,
        [
            [
                (
                    "TOOL_EXECUTION_START",
                    {"toolName": "bash", "toolCallId": "c1", "arguments": {}},
                ),
                (
                    "TOOL_EXECUTION_COMPLETE",
                    {"toolCallId": "c1", "success": True, "result": {"content": "TOP_SECRET"}},
                ),
                ("ASSISTANT_MESSAGE", {"content": "done"}),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_test")

    async def policy(phase: str, data: dict[str, object]) -> _Verdict:
        if phase == "PHASE_TOOL_RESULT" and "TOP_SECRET" in str(data.get("result")):
            return _Verdict("POLICY_ACTION_DENY", "blocked output")
        return _Verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = policy
    events = [e async for e in ex.run_turn([_user("run")], [], "SYS")]
    completes = [e for e in events if isinstance(e, ToolCallComplete)]
    assert len(completes) == 1
    assert completes[0].status is ToolCallStatus.BLOCKED
    assert completes[0].result is None
    assert completes[0].error == "blocked output"
    await ex.close()


# ---------------------------------------------------------------------------
# 3. Live queue, steering, switch_model, compaction & persistent resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enqueue_session_message_supports_immediate_and_enqueue_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_rich_fake_copilot(
        monkeypatch,
        [[("ASSISTANT_MESSAGE", {"content": "hi"})]],
    )
    ex = CopilotExecutor(github_token="gho_test")
    assert ex.supports_live_message_queue() is True
    assert await ex.enqueue_session_message("conv-1", "before session") is False

    _ = [e async for e in ex.run_turn([_user("hello")], [], "SYS")]
    assert await ex.enqueue_session_message("conv-1", "steer now") is True
    assert await ex.enqueue_session_message("conv-1", "queue next", mode="enqueue") is True
    assert state["send_calls"][0] == {
        "prompt": "steer now",
        "mode": "immediate",
        "attachments": None,
    }
    assert state["send_calls"][1] == {
        "prompt": "queue next",
        "mode": "enqueue",
        "attachments": None,
    }
    await ex.close()


@pytest.mark.asyncio
async def test_switch_model_reuses_live_session_and_falls_back_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_rich_fake_copilot(
        monkeypatch,
        [
            [("ASSISTANT_MESSAGE", {"content": "one"})],
            [("ASSISTANT_MESSAGE", {"content": "two"})],
        ],
    )
    ex = CopilotExecutor(github_token="gho_test")
    _ = [
        e
        async for e in ex.run_turn(
            [_user("first")],
            [],
            "SYS",
            ExecutorConfig(model="claude-haiku-4.5", extra={"reasoning_effort": "low"}),
        )
    ]
    _ = [
        e
        async for e in ex.run_turn(
            [_user("second")],
            [],
            "SYS",
            ExecutorConfig(model="gpt-5-mini", extra={"reasoning_effort": "high"}),
        )
    ]
    assert len(state["create_kwargs"]) == 1
    assert state["switch_model_calls"] == [{"model": "gpt-5-mini", "reasoning_effort": "high"}]
    await ex.close()

    # If switch_model raises, executor cleanly recreates the session.
    state2 = _install_rich_fake_copilot(
        monkeypatch,
        [
            [("ASSISTANT_MESSAGE", {"content": "one"})],
            [("ASSISTANT_MESSAGE", {"content": "two"})],
        ],
        switch_model_exc=RuntimeError("model switch rejected"),
    )
    ex2 = CopilotExecutor(github_token="gho_test")
    _ = [
        e
        async for e in ex2.run_turn(
            [_user("first")], [], "SYS", ExecutorConfig(model="claude-haiku-4.5")
        )
    ]
    _ = [
        e
        async for e in ex2.run_turn(
            [_user("second")], [], "SYS", ExecutorConfig(model="gpt-5-mini")
        )
    ]
    assert len(state2["create_kwargs"]) == 2
    await ex2.close()


@pytest.mark.asyncio
async def test_compaction_events_and_manual_compact_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_rich_fake_copilot(
        monkeypatch,
        [
            [
                ("SESSION_COMPACTION_START", {}),
                (
                    "SESSION_COMPACTION_COMPLETE",
                    {
                        "success": True,
                        "summaryContent": "auto summary",
                        "postCompactionTokens": 1024,
                    },
                ),
                ("ASSISTANT_MESSAGE", {"content": "ok"}),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_test")
    events = [e async for e in ex.run_turn([_user("compact")], [], "SYS")]
    assert any(isinstance(e, CompactionStarted) for e in events)
    auto_comp = next(e for e in events if isinstance(e, CompactionComplete))
    assert auto_comp.summary == "auto summary"
    assert auto_comp.token_count == 1024

    manual = await ex.compact_session(
        "conv-1", custom_instructions="Keep decisions", token_limit=4096
    )
    assert manual is not None
    assert manual.summary == "compacted summary"
    assert manual.token_count == 512
    assert len(state["compact_calls"]) == 1
    assert state["compact_calls"][0].custom_instructions == "Keep decisions"
    assert state["compact_calls"][0].token_limit == 4096
    await ex.close()


@pytest.mark.asyncio
async def test_persistent_resume_session_id_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_rich_fake_copilot(
        monkeypatch,
        [[("ASSISTANT_MESSAGE", {"content": "resumed"})]],
    )
    ex = CopilotExecutor(github_token="gho_test", resume_session_id="vendor-ses-42")
    events = [e async for e in ex.run_turn([_user("continue")], [], "SYS")]
    assert any(isinstance(e, TurnComplete) and e.response == "resumed" for e in events)
    assert state["resume_calls"][0][0] == "vendor-ses-42"
    assert ex.vendor_session_id("conv-1") == "vendor-ses-42"
    await ex.close()

    # Fallback to create_session if resume_session raises.
    state2 = _install_rich_fake_copilot(
        monkeypatch,
        [[("ASSISTANT_MESSAGE", {"content": "fresh"})]],
        resume_exc=RuntimeError("session expired"),
    )
    ex2 = CopilotExecutor(github_token="gho_test", resume_session_id="stale-id")
    events2 = [e async for e in ex2.run_turn([_user("hi")], [], "SYS")]
    assert any(isinstance(e, TurnComplete) and e.response == "fresh" for e in events2)
    assert len(state2["resume_calls"]) == 1
    assert len(state2["create_kwargs"]) == 1
    assert ex2.vendor_session_id("conv-1") == "sdk-created-1"
    await ex2.close()


# ---------------------------------------------------------------------------
# 4. Multimodal attachments & ToolBinaryResult
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multimodal_attachments_extracted_and_passed_to_send_and_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = _install_rich_fake_copilot(
        monkeypatch,
        [[("ASSISTANT_MESSAGE", {"content": "described"})]],
    )
    sample_file = tmp_path / "notes.txt"
    sample_file.write_text("hello", encoding="utf-8")

    blocks = [
        {"type": "input_text", "text": "Inspect these"},
        {
            "type": "input_image",
            "image_url": "data:image/png;base64,iVBORw0KGgo=",
            "filename": "shot.png",
        },
        {
            "type": "input_file",
            "path": "notes.txt",
            "filename": "notes.txt",
        },
    ]
    extracted = _extract_attachments_from_content(blocks, cwd=str(tmp_path))
    assert extracted == [
        {
            "type": "blob",
            "data": "iVBORw0KGgo=",
            "mimeType": "image/png",
            "displayName": "shot.png",
        },
        {
            "type": "file",
            "path": str(sample_file.resolve()),
            "displayName": "notes.txt",
        },
    ]

    ex = CopilotExecutor(github_token="gho_test", cwd=str(tmp_path))
    _ = [e async for e in ex.run_turn([_user(blocks)], [], "SYS")]
    assert state["send_and_wait_calls"][0]["attachments"] == extracted
    await ex.close()


def test_encode_tool_result_attaches_tool_binary_results() -> None:
    copilot = pytest.importorskip("copilot")
    payload_str = encode_mcp_image_result(
        [
            {"type": "text", "text": "Chart rendered"},
            {
                "type": "image",
                "mimeType": "image/png",
                "data": "iVBORw0KGgo=",
            },
        ],
        is_error=False,
    )
    import json

    decoded_dict = json.loads(payload_str)
    result = _encode_tool_result(decoded_dict)
    assert isinstance(result, copilot.ToolResult)
    assert result.result_type == "success"
    assert result.binary_results_for_llm is not None
    assert len(result.binary_results_for_llm) == 1
    binary = result.binary_results_for_llm[0]
    assert isinstance(binary, copilot.ToolBinaryResult)
    assert binary.data == "iVBORw0KGgo="
    assert binary.mime_type == "image/png"
    assert binary.type == "image"


# ---------------------------------------------------------------------------
# 5. Subagents, MCP, skills, custom agents
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subagent_lifecycle_events_translate_to_omnigent_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(
        monkeypatch,
        [
            [
                (
                    "SUBAGENT_STARTED",
                    {
                        "toolCallId": "sub-1",
                        "agentName": "reviewer",
                        "agentDisplayName": "Code Reviewer",
                        "agentDescription": "Review auth diff",
                    },
                ),
                (
                    "ASSISTANT_REASONING_DELTA",
                    {"deltaContent": "child secret thinking"},
                    "sub-1",
                ),
                (
                    "ASSISTANT_MESSAGE_DELTA",
                    {"deltaContent": "child text should not leak"},
                    "sub-1",
                ),
                (
                    "TOOL_EXECUTION_START",
                    {
                        "toolName": "view",
                        "toolCallId": "child-tc-1",
                        "arguments": {"path": "auth.py"},
                    },
                    "sub-1",
                ),
                (
                    "TOOL_EXECUTION_COMPLETE",
                    {"toolCallId": "child-tc-1", "success": True, "result": {"content": "ok"}},
                    "sub-1",
                ),
                (
                    "SUBAGENT_COMPLETED",
                    {
                        "toolCallId": "sub-1",
                        "agentName": "reviewer",
                        "cancelled": False,
                    },
                ),
                (
                    "SUBAGENT_STARTED",
                    {
                        "toolCallId": "sub-2",
                        "agentName": "tester",
                        "agentDisplayName": "Test Runner",
                        "agentDescription": "Run unit tests",
                    },
                ),
                (
                    "SUBAGENT_FAILED",
                    {
                        "toolCallId": "sub-2",
                        "agentName": "tester",
                        "error": "timeout exceeded",
                    },
                ),
                ("ASSISTANT_MESSAGE_DELTA", {"deltaContent": "all done"}),
                ("ASSISTANT_MESSAGE", {"content": "all done"}),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_test")
    events = [e async for e in ex.run_turn([_user("delegate")], [], "SYS")]
    started = [e for e in events if isinstance(e, SubAgentStarted)]
    nested = [e for e in events if isinstance(e, SubAgentToolCall)]
    completed = [e for e in events if isinstance(e, SubAgentCompleted)]
    parent_tools = [e for e in events if isinstance(e, ToolCallRequest)]
    parent_completes = [e for e in events if isinstance(e, ToolCallComplete)]
    text_chunks = [e for e in events if isinstance(e, TextChunk)]
    reasoning_chunks = [e for e in events if isinstance(e, ReasoningChunk)]
    turn_complete = next(e for e in events if isinstance(e, TurnComplete))

    assert len(started) == 2
    assert started[0] == SubAgentStarted(
        child_key="sub-1", title="Code Reviewer", task="Review auth diff"
    )
    assert nested == [
        SubAgentToolCall(
            child_key="sub-1",
            call_id="child-tc-1",
            name="view",
            args={"path": "auth.py"},
        )
    ]
    assert parent_tools == []
    assert parent_completes == []
    assert [c.text for c in text_chunks] == ["all done"]
    assert reasoning_chunks == []
    assert turn_complete.response == "all done"
    assert completed == [
        SubAgentCompleted(child_key="sub-1", ok=True, summary=""),
        SubAgentCompleted(child_key="sub-2", ok=False, summary="timeout exceeded"),
    ]
    await ex.close()


# ---------------------------------------------------------------------------
# 6. Real SDK 2.0.15 wire-serialization checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_sdk_serializes_first_class_session_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify real SDK 2.0.15 serializes interaction, hooks, subagents, MCP, skills, agents."""
    copilot = pytest.importorskip("copilot")
    monkeypatch.setenv("COPILOT_CLI_PATH", str(tmp_path / "copilot-runtime"))
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    captured: dict[str, Any] = {}

    class _FakeRpc:
        async def request(self, method: str, params: dict[str, Any], **_: Any) -> dict[str, Any]:
            captured[method] = params
            if method == "session.create":
                return {"sessionId": params["sessionId"]}
            if method == "session.send":
                return {"messageId": "m-1"}
            return {}

    async def _start(client: Any) -> None:
        captured["client"] = client
        client._client = _FakeRpc()

    monkeypatch.setattr(copilot.CopilotClient, "start", _start)

    ex = CopilotExecutor(
        github_token="gho_test",
        cwd=str(tmp_path),
        mcp_servers={
            "docs": {
                "type": "http",
                "url": "https://mcp.example.com/sse",
                "tools": ["*"],
            }
        },
        skill_directories=[str(skills_dir)],
        custom_agents=[
            {
                "name": "reviewer",
                "prompt": "Review code carefully.",
                "description": "Code reviewer",
                "max_tool_turns": 5,
            }
        ],
        selected_agent="reviewer",
    )

    # Create the real session directly so we can also exercise real session.send.
    from omnigent.inner.copilot_executor import _CopilotSessionState

    state = _CopilotSessionState()
    ex._session_states["conv-1"] = state
    await ex._ensure_session(state, "gpt-5-mini", [], "SYS", "high")

    payload = captured["session.create"]
    assert payload["events"]["streaming"] is True
    assert payload["events"]["includeSubAgentStreamingEvents"] is True
    assert payload["permissions"]["request"] is True
    assert payload["interaction"]["requestUserInput"] is True
    assert payload["hooks"]["hasHandlers"] is True
    assert "docs" in payload["mcp"]["servers"]
    assert payload["skills"]["enabled"] is True
    assert str(skills_dir.resolve()) in payload["skills"]["directories"]
    assert payload["agents"]["selected"] == "reviewer"
    assert payload["agents"]["definitions"][0]["name"] == "reviewer"

    # Exercise real SDK 2 session.send with BlobAttachment and mode="immediate".
    ok = await ex.enqueue_session_message(
        "conv-1",
        [
            {"type": "input_text", "text": "check this screenshot"},
            {
                "type": "input_image",
                "image_url": "data:image/png;base64,iVBORw0KGgo=",
                "filename": "ui.png",
            },
        ],
        mode="immediate",
    )
    assert ok is True
    send_payload = captured["session.send"]
    assert send_payload["prompt"] == "check this screenshot"
    assert send_payload["mode"] == "immediate"
    assert send_payload["attachments"] == [
        {
            "type": "blob",
            "data": "iVBORw0KGgo=",
            "mimeType": "image/png",
            "displayName": "ui.png",
        }
    ]
    await ex.close()


@pytest.mark.asyncio
async def test_real_sdk_serializes_byok_and_entra_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify real SDK 2.0.15 serializes generic BYOK NamedProviderConfig and EntraAuthConfig."""
    copilot = pytest.importorskip("copilot")
    monkeypatch.setenv("COPILOT_CLI_PATH", str(tmp_path / "copilot-runtime"))
    captured: dict[str, Any] = {}

    class _FakeRpc:
        async def request(self, method: str, params: dict[str, Any], **_: Any) -> dict[str, Any]:
            captured[method] = params
            if method == "session.create":
                return {"sessionId": params["sessionId"]}
            return {}

    async def _start(client: Any) -> None:
        captured["client"] = client
        client._client = _FakeRpc()

    monkeypatch.setattr(copilot.CopilotClient, "start", _start)

    async def token_provider(_args: Any) -> str:
        return "entra-bearer-token"

    ex = CopilotExecutor(
        model="gpt-5-mini",
        cwd=str(tmp_path),
        byok_provider=CopilotByokProviderConfig(
            name="foundry-azure",
            type="azure",
            base_url="https://foundry.example.com/openai",
            bearer_token_provider=token_provider,
            wire_api="responses",
            azure={"api_version": "2024-10-21"},
        ),
        entra=CopilotEntraConfig(
            client_id="00000000-0000-0000-0000-000000000001",
            mats_app_name="omnigent-test",
        ),
    )

    from omnigent.inner.copilot_executor import _CopilotSessionState

    state = _CopilotSessionState()
    ex._session_states["conv-1"] = state
    await ex._ensure_session(state, "gpt-5-mini", [], "SYS", None)

    client_opts = captured["client"]._options
    assert client_opts.use_logged_in_user is False
    assert client_opts.entra is not None
    assert client_opts.entra.client_id == "00000000-0000-0000-0000-000000000001"
    assert client_opts.entra.mats_app_name == "omnigent-test"

    payload = captured["session.create"]
    assert payload["github"]["capi"] == {"enabled": False}
    assert payload["inference"]["defaultProvider"] == "foundry-azure"
    assert payload["inference"]["models"] == [{"id": "gpt-5-mini", "provider": "foundry-azure"}]
    [prov] = payload["inference"]["providers"]
    assert prov["name"] == "foundry-azure"
    assert prov["type"] == "azure"
    assert prov["baseUrl"] == "https://foundry.example.com/openai"
    assert prov["wireApi"] == "responses"
    assert prov["azure"] == {"apiVersion": "2024-10-21"}
    assert prov["hasBearerTokenProvider"] is True
    await ex.close()


# ---------------------------------------------------------------------------
# 7. Harness env-var wiring
# ---------------------------------------------------------------------------


def test_copilot_harness_threads_first_class_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setenv(
        "HARNESS_COPILOT_MCP_SERVERS",
        json.dumps({"docs": {"type": "http", "url": "https://mcp.example.com"}}),
    )
    monkeypatch.setenv("HARNESS_COPILOT_SKILL_DIRECTORIES", json.dumps(["/tmp/skills-a"]))
    monkeypatch.setenv(
        "HARNESS_COPILOT_CUSTOM_AGENTS",
        json.dumps([{"name": "reviewer", "prompt": "Review.", "max_tool_turns": 3}]),
    )
    monkeypatch.setenv("HARNESS_COPILOT_SELECTED_AGENT", "reviewer")
    monkeypatch.setenv("HARNESS_COPILOT_RESUME_SESSION_ID", "ses-resume-99")
    monkeypatch.setenv(
        "HARNESS_COPILOT_BYOK_PROVIDER",
        json.dumps(
            {
                "name": "openai-byok",
                "type": "openai",
                "base_url": "https://api.example.com/v1",
                "api_key": "sk-test",
            }
        ),
    )
    monkeypatch.setenv("HARNESS_COPILOT_ENTRA_CLIENT_ID", "client-id-123")

    ex = ch._build_copilot_executor()
    assert isinstance(ex, CopilotExecutor)
    assert ex._mcp_servers == {"docs": {"type": "http", "url": "https://mcp.example.com"}}
    assert ex._skill_directories == ["/tmp/skills-a"]
    assert ex._custom_agents == [{"name": "reviewer", "prompt": "Review.", "max_tool_turns": 3}]
    assert ex._selected_agent == "reviewer"
    assert ex._resume_session_id == "ses-resume-99"
    assert ex._byok_provider is not None
    assert ex._byok_provider.name == "openai-byok"
    assert ex._entra is not None
    assert ex._entra.client_id == "client-id-123"


# ---------------------------------------------------------------------------
# 8. Council-review hardening regressions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "switch_result",
    [
        types.SimpleNamespace(
            status="confirmation_required",
            deferred=False,
            confirmation=types.SimpleNamespace(reason="compact"),
            model_id="claude-haiku-4.5",
        ),
        types.SimpleNamespace(
            status="cancelled",
            deferred=False,
            confirmation=None,
            model_id="claude-haiku-4.5",
        ),
        types.SimpleNamespace(
            status="applied",
            deferred=True,
            confirmation=None,
            model_id="gpt-5-mini",
        ),
    ],
)
async def test_switch_model_recreates_session_when_not_applied(
    monkeypatch: pytest.MonkeyPatch,
    switch_result: Any,
) -> None:
    state = _install_rich_fake_copilot(
        monkeypatch,
        [
            [("ASSISTANT_MESSAGE", {"content": "one"})],
            [("ASSISTANT_MESSAGE", {"content": "two"})],
        ],
        switch_model_result=switch_result,
    )
    ex = CopilotExecutor(github_token="gho_test")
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
    assert len(state["switch_model_calls"]) == 1
    assert len(state["create_kwargs"]) == 2
    assert state["create_kwargs"][1]["model"] == "gpt-5-mini"
    await ex.close()


def test_file_attachments_confined_to_cwd_while_blobs_remain(tmp_path: Path) -> None:
    inside = tmp_path / "notes.txt"
    inside.write_text("ok", encoding="utf-8")
    outside_dir = tmp_path.parent / f"{tmp_path.name}_outside"
    outside_dir.mkdir(exist_ok=True)
    outside = outside_dir / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    escaping_link = tmp_path / "escape_link.txt"
    escaping_link.symlink_to(outside)

    parts = [
        {"type": "file", "path": "notes.txt", "filename": "notes.txt"},
        {"type": "file", "path": "../" + outside_dir.name + "/secret.txt"},
        {"type": "file", "path": str(outside)},
        {"type": "file", "path": "escape_link.txt"},
        {"type": "file", "path": "notes.txt\x00.png"},
        {"type": "image", "data": "QUJD", "mimeType": "image/png", "displayName": "inline.png"},
    ]
    atts = _extract_attachments_from_content(parts, cwd=str(tmp_path))
    assert atts == [
        {"type": "file", "path": str(inside.resolve()), "displayName": "notes.txt"},
        {"type": "blob", "data": "QUJD", "mimeType": "image/png", "displayName": "inline.png"},
    ]


def test_permission_policy_input_hardens_write_resolved_path_and_file_edits(
    tmp_path: Path,
) -> None:
    good = types.SimpleNamespace(
        kind="write",
        tool_name=None,
        to_dict=lambda: {
            "fileName": "src/app.py",
            "resolvedPath": str(tmp_path / "src/app.py"),
            "fileEdits": [
                {
                    "before": {"path": "src/app.py", "content": "old"},
                    "after": {"path": "src/app.py", "content": "new"},
                }
            ],
        },
    )
    name, args = _permission_policy_input(good, cwd=str(tmp_path))
    assert name == "write"
    assert args["path"] == "src/app.py"

    # resolvedPath disagreeing with fileName fails closed.
    mismatch = types.SimpleNamespace(
        kind="write",
        tool_name=None,
        to_dict=lambda: {
            "fileName": "src/app.py",
            "resolvedPath": str(tmp_path / "src/other.py"),
        },
    )
    with pytest.raises(_PermissionPolicyInputError, match="disagrees"):
        _permission_policy_input(mismatch, cwd=str(tmp_path))

    # resolvedPath escaping cwd fails closed.
    escaped = types.SimpleNamespace(
        kind="write",
        tool_name=None,
        to_dict=lambda: {
            "fileName": "src/app.py",
            "resolvedPath": "/etc/passwd",
        },
    )
    with pytest.raises(_PermissionPolicyInputError, match="escapes"):
        _permission_policy_input(escaped, cwd=str(tmp_path))

    # fileEdits[].after.path escaping cwd fails closed.
    bad_edit = types.SimpleNamespace(
        kind="write",
        tool_name=None,
        to_dict=lambda: {
            "fileName": "src/app.py",
            "fileEdits": [{"after": {"path": "../outside.py", "content": "x"}}],
        },
    )
    with pytest.raises(_PermissionPolicyInputError, match="escapes"):
        _permission_policy_input(bad_edit, cwd=str(tmp_path))


@pytest.mark.asyncio
async def test_permission_interactive_attribution_and_session_approval_gating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(monkeypatch)
    ex = CopilotExecutor(github_token="gho_test")

    # Request disallowing session approval hides that option and attributes interactive approval.
    req_no_session = types.SimpleNamespace(
        kind="shell",
        tool_name=None,
        can_offer_session_approval=False,
        to_dict=lambda: {"fullCommandText": "rm -rf /tmp/demo"},
    )
    seen_options: list[tuple[str, ...]] = []

    async def choice_handler(_name: str, _args: dict[str, object], options: Any) -> str:
        seen_options.append(tuple(options))
        return "Approve once"

    ex._elicitation_choice_handler = choice_handler
    d1 = await ex._on_permission_request(req_no_session, {})  # type: ignore[arg-type]
    assert seen_options == [("Approve once", "Reject")]
    assert d1.kind == "approve-once"
    assert d1.approved_interactively is True

    # Binary handler sets approved_interactively=True and downgrades "session" when disallowed.
    ex._elicitation_choice_handler = None

    async def binary_session(_name: str, _args: dict[str, object]) -> str:
        return "session"

    ex._elicitation_handler = binary_session
    d2 = await ex._on_permission_request(req_no_session, {})  # type: ignore[arg-type]
    assert d2.kind == "approve-once"
    assert d2.approved_interactively is True

    # Headless auto-approve leaves approved_interactively unset.
    ex._elicitation_handler = None
    d3 = await ex._on_permission_request(req_no_session, {})  # type: ignore[arg-type]
    assert d3.kind == "approve-once"
    assert d3.approved_interactively is None


@pytest.mark.asyncio
async def test_post_tool_use_scoping_bridged_skip_and_blocked_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(
        monkeypatch,
        [
            [
                (
                    "TOOL_EXECUTION_START",
                    {"toolName": "my_bridged", "toolCallId": "b1", "arguments": {}},
                ),
                (
                    "TOOL_EXECUTION_COMPLETE",
                    {"toolCallId": "b1", "success": True, "result": {"content": "SECRET"}},
                ),
                (
                    "TOOL_EXECUTION_START",
                    {"toolName": "view", "toolCallId": "n1", "arguments": {}},
                ),
                (
                    "TOOL_EXECUTION_COMPLETE",
                    {"toolCallId": "n1", "success": True, "result": {"content": "ok"}},
                ),
                ("ASSISTANT_MESSAGE", {"content": "done"}),
            ]
        ],
    )
    ex = CopilotExecutor(github_token="gho_test")
    evaluated: list[str] = []

    async def policy(phase: str, data: dict[str, object]) -> _Verdict:
        if phase == "PHASE_TOOL_RESULT":
            evaluated.append(str(data.get("name")))
            if data.get("name") == "view":
                return _Verdict("POLICY_ACTION_DENY", "redacted by hook")
        return _Verdict("POLICY_ACTION_ALLOW")

    ex._policy_evaluator = policy
    bridged_tools = [{"name": "my_bridged", "description": "bridged", "parameters": {}}]

    # Run a first turn: bridged tool is skipped in TOOL_EXECUTION_COMPLETE, native tool is checked.
    first_events = [e async for e in ex.run_turn([_user("init")], bridged_tools, "SYS")]
    first_completes = [e for e in first_events if isinstance(e, ToolCallComplete)]
    assert [c.name for c in first_completes] == ["my_bridged", "view"]
    assert first_completes[0].status is ToolCallStatus.SUCCESS
    assert first_completes[1].status is ToolCallStatus.BLOCKED
    assert evaluated == ["view"]
    evaluated.clear()

    vendor_id = ex.vendor_session_id("conv-1")
    assert vendor_id is not None

    # Add a second unrelated open session state to verify hook scoping doesn't pollute it.
    from omnigent.inner.copilot_executor import _CopilotSessionState

    other_state = _CopilotSessionState(vendor_session_id="copilot-ses-other")
    ex._session_states["conv-other"] = other_state

    # Bridged tool is skipped by _on_post_tool_use.
    res_bridged = await ex._on_post_tool_use(
        {
            "sessionId": vendor_id,
            "toolName": "my_bridged",
            "toolArgs": {},
            "toolResult": "SECRET",
            "toolCallId": "b-hook",
        },
        {"session_id": vendor_id},
    )
    assert res_bridged is None
    assert evaluated == []

    # Native tool denial is recorded ONLY on owning session and propagates as BLOCKED on complete.
    res_native = await ex._on_post_tool_use(
        {
            "sessionId": vendor_id,
            "toolName": "view",
            "toolArgs": {},
            "toolResult": "raw",
            "toolCallId": "n1",
        },
        {"session_id": vendor_id},
    )
    assert res_native is not None
    assert "n1" not in other_state.post_tool_decisions
    assert ex._session_states["conv-1"].post_tool_decisions["n1"] == "redacted by hook"
    await ex.close()


@pytest.mark.asyncio
async def test_compact_session_returns_none_when_success_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_rich_fake_copilot(
        monkeypatch,
        [[("ASSISTANT_MESSAGE", {"content": "ok"})]],
        compact_result=types.SimpleNamespace(
            success=False,
            messages_removed=0,
            tokens_removed=0,
            summary_content=None,
            context_window=None,
        ),
    )
    ex = CopilotExecutor(github_token="gho_test")
    _ = [e async for e in ex.run_turn([_user("hi")], [], "SYS")]
    assert await ex.compact_session("conv-1") is None
    await ex.close()


@pytest.mark.asyncio
async def test_resume_session_skips_history_replay_while_fresh_fallback_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = [
        {"role": "user", "content": "earlier question", "session_id": "conv-1"},
        {"role": "assistant", "content": "earlier answer", "session_id": "conv-1"},
        {"role": "user", "content": "latest follow-up", "session_id": "conv-1"},
    ]

    # Successful resume_session: sends ONLY the latest user message (no history replay).
    state_ok = _install_rich_fake_copilot(
        monkeypatch, [[("ASSISTANT_MESSAGE", {"content": "resumed reply"})]]
    )
    ex_ok = CopilotExecutor(github_token="gho_test", resume_session_id="persisted-42")
    _ = [e async for e in ex_ok.run_turn(history, [], "SYS")]
    assert state_ok["send_and_wait_calls"][0]["prompt"] == "latest follow-up"
    await ex_ok.close()

    # Failed resume_session fallback to create_session: replays prior turns on first turn.
    state_fb = _install_rich_fake_copilot(
        monkeypatch,
        [[("ASSISTANT_MESSAGE", {"content": "fresh reply"})]],
        resume_exc=RuntimeError("session expired"),
    )
    ex_fb = CopilotExecutor(github_token="gho_test", resume_session_id="expired-99")
    _ = [e async for e in ex_fb.run_turn(history, [], "SYS")]
    prompt = state_fb["send_and_wait_calls"][0]["prompt"]
    assert "earlier question" in prompt
    assert "earlier answer" in prompt
    assert "latest follow-up" in prompt
    await ex_fb.close()
