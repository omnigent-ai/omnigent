"""Unit and live-echo smoke tests for built-in ``muse`` and ``muse-native`` harnesses."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from omnigent._wrapper_labels import MUSE_NATIVE_WRAPPER_VALUE
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_plugins import (
    MUSE_NATIVE_CODING_AGENT,
    harness_capabilities,
    harness_labels,
    model_env_keys,
    valid_harnesses,
)
from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.muse_native.bridge import (
    BRIDGE_DIR_ENV_VAR,
    build_muse_native_spawn_env,
    native_input_ready,
    prepare_bridge_dir,
    read_tmux_target,
    write_tmux_target,
)
from omnigent.harnesses.muse_native.main import (
    _materialize_muse_agent_spec,
    build_native_muse_launch,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    CompactionComplete,
    ExecutorConfig,
    ExecutorError,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnCancelled,
    TurnComplete,
)
from omnigent.inner.muse.msp_client import (
    MspApprovalRequested,
    MspClient,
    MspError,
    MspItemUpdate,
    MspTurnCompleted,
)
from omnigent.inner.muse.msp_transport import MspTransport
from omnigent.inner.muse.muse_executor import (
    MuseApprovalChoice,
    MuseApprovalRequested,
    MuseCompactionCompleted,
    MuseEvent,
    MuseExecutor,
    MuseImageInput,
    MuseInputPart,
    MuseTextDelta,
    MuseTextInput,
    MuseToolCall,
    MuseTransportError,
    MuseTurnFinished,
)
from omnigent.inner.muse.omnigent_mcp import OmnigentMuseMcp
from omnigent.inner.muse_harness import build_muse_spawn_env, create_app
from omnigent.inner.muse_native_executor import MuseNativeExecutor
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.onboarding.harness_install import MUSE_KEY, required_cli_for_harness


class _FakeMuseTransport:
    def __init__(self, events: list[MuseEvent] | None = None) -> None:
        self.events = events or [MuseTextDelta("ok"), MuseTurnFinished("t-1", "completed")]
        self.starts: list[dict[str, Any]] = []
        self.model_switches: list[tuple[str, str]] = []
        self.turns: list[list[MuseInputPart]] = []
        self.steers: list[tuple[str, str, list[MuseInputPart]]] = []
        self.approval_decisions: list[tuple[str, str, str]] = []
        self.active_provider: str | None = "echo"
        self.closed = False

    async def start_session(self, **kwargs: Any) -> str:
        self.starts.append(kwargs)
        return "sess-1"

    async def set_model(self, session_id: str, model: str) -> None:
        self.model_switches.append((session_id, model))

    async def run_turn(
        self,
        session_id: str,
        *,
        parts: Sequence[MuseInputPart],
        reasoning_effort: str | None,
    ) -> AsyncIterator[MuseEvent]:
        del session_id, reasoning_effort
        self.turns.append(list(parts))
        for event in self.events:
            yield event

    async def decide_approval(self, session_id: str, approval_id: str, choice_id: str) -> None:
        self.approval_decisions.append((session_id, approval_id, choice_id))

    async def steer_turn(
        self,
        session_id: str,
        turn_id: str,
        *,
        parts: Sequence[MuseInputPart],
    ) -> bool:
        self.steers.append((session_id, turn_id, list(parts)))
        return True

    async def interrupt_turn(self, session_id: str, turn_id: str | None) -> bool:
        del session_id, turn_id
        return True

    async def close(self) -> None:
        self.closed = True


def test_muse_and_muse_native_are_registered_builtin_harnesses() -> None:
    harnesses = valid_harnesses()
    assert "muse" in harnesses
    assert "muse-native" in harnesses
    assert canonicalize_harness("muse-code") == "muse"
    assert canonicalize_harness("native-muse") == "muse-native"
    assert model_env_keys()["muse"] == "HARNESS_MUSE_MODEL"
    assert harness_labels()["muse"] == "Muse"

    agent = native_coding_agent_for_harness("native-muse")
    assert agent is MUSE_NATIVE_CODING_AGENT
    assert agent is native_coding_agent_for_harness("muse-native")
    assert agent.wrapper_label == MUSE_NATIVE_WRAPPER_VALUE

    caps = harness_capabilities()
    assert caps["muse"].images is True
    assert caps["muse-native"].steering is True

    install_spec = required_cli_for_harness("muse")
    assert install_spec is not None
    assert install_spec.binary == MUSE_KEY
    assert required_cli_for_harness("muse-native") == install_spec


def test_build_muse_spawn_env_maps_spec_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "HARNESS_MUSE_MODEL",
        "HARNESS_MUSE_CWD",
        "HARNESS_MUSE_APPROVAL_MODE",
        "HARNESS_MUSE_PROVIDER",
        "HARNESS_MUSE_REASONING_EFFORT",
        "HARNESS_MUSE_TURN_IDLE_TIMEOUT",
        "HARNESS_MUSE_OS_ENV",
        "HARNESS_MUSE_ENV_PASSTHROUGH",
    ):
        monkeypatch.delenv(var, raising=False)
    spec = SimpleNamespace(
        executor=SimpleNamespace(
            model="muse-spark",
            reasoning_effort="high",
            config={
                "harness": "muse",
                "provider": "meta",
                "approval_mode": "onRequest",
                "turn_idle_timeout": 120,
                "env_passthrough": ["META_API_KEY"],
            },
        ),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
    )

    env = build_muse_spawn_env(spec, cwd="/tmp/project")

    assert env["HARNESS_MUSE_MODEL"] == "muse-spark"
    assert env["HARNESS_MUSE_CWD"] == "/tmp/project"
    assert env["HARNESS_MUSE_PROVIDER"] == "meta"
    assert env["HARNESS_MUSE_APPROVAL_MODE"] == "onRequest"
    assert env["HARNESS_MUSE_REASONING_EFFORT"] == "high"
    assert env["HARNESS_MUSE_TURN_IDLE_TIMEOUT"] == "120"
    assert env["HARNESS_MUSE_ENV_PASSTHROUGH"] == "META_API_KEY"
    assert json.loads(env["HARNESS_MUSE_OS_ENV"])["type"] == "caller_process"


def test_muse_create_app_returns_fastapi_app() -> None:
    app = create_app()
    assert app is not None


async def test_muse_executor_live_model_switch_and_multimodal_attachments() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport, model="muse-spark")
    png_b64 = base64.b64encode(b"\x89PNG-test").decode("ascii")
    txt_b64 = base64.b64encode(b"hello\n").decode("ascii")

    first = [
        event
        async for event in executor.run_turn(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Inspect"},
                        {"type": "input_image", "image_url": f"data:image/png;base64,{png_b64}"},
                        {
                            "type": "input_file",
                            "filename": "/secret/path/note.txt",
                            "file_data": f"data:text/plain;base64,{txt_b64}",
                        },
                    ],
                }
            ],
            tools=[],
            system_prompt="Rules.",
        )
    ]
    assert first == [TextChunk("ok"), TurnComplete(response="ok", usage=None)]
    assert transport.turns[0] == [
        MuseTextInput("Rules.\n\nInspect"),
        MuseImageInput("image/png", png_b64),
        MuseTextInput(
            '<attached_file name="note.txt" media_type="text/plain">\nhello\n\n</attached_file>'
        ),
    ]

    # Live model switch on idle session without restarting
    second = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "follow up"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="muse-glimmer"),
        )
    ]
    assert isinstance(second[-1], TurnComplete)
    assert len(transport.starts) == 1
    assert transport.model_switches == [("sess-1", "muse-glimmer")]


async def test_muse_executor_rejects_unsupported_attachment() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": [{"type": "input_audio", "data": "abc"}]}],
            tools=[],
            system_prompt="",
        )
    ]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].preserve_session is True


async def test_muse_executor_passes_omnigent_mcp_server_on_start() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)

    async def tool_executor(name: str, arguments: dict[str, Any]) -> Any:
        del name, arguments
        return {"result": "ok"}

    executor._tool_executor = tool_executor
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[
                {
                    "name": "sys_session_get_info",
                    "description": "Inspect the current session.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            system_prompt="",
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    assert len(transport.starts) == 1
    mcp_servers = transport.starts[0]["mcp_servers"]
    assert mcp_servers is not None
    assert list(mcp_servers) == ["omnigent"]
    server = mcp_servers["omnigent"]
    assert server["transport"] == "stdio"
    assert server["mode"] == "optional"
    assert server["command"]
    assert server["args"]


async def test_muse_executor_steers_active_turn() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    executor._transport = transport
    executor._session_id = "sess-1"
    executor._active_turn_id = "turn-1"

    assert await executor.enqueue_session_message("key", "correct that") is True
    assert transport.steers == [("sess-1", "turn-1", [MuseTextInput("correct that")])]


async def test_omnigent_muse_mcp_bridge_serves_tools_and_calls() -> None:
    bridge = OmnigentMuseMcp()
    calls: list[tuple[str, dict[str, Any]]] = []

    async def tool_executor(name: str, arguments: dict[str, Any]) -> Any:
        calls.append((name, arguments))
        return {"answer": 7}

    try:
        servers = bridge.session_start_servers(
            tools=[
                {
                    "name": "sys_session_get_info",
                    "description": "Inspect the current session.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_executor=tool_executor,
            loop=asyncio.get_running_loop(),
        )
        assert list(servers) == ["omnigent"]
        assert servers["omnigent"]["transport"] == "stdio"
        assert servers["omnigent"]["mode"] == "optional"

        assert bridge._bridge_dir is not None
        bridge_dir = bridge._bridge_dir
        listed = claude_bridge._handle_mcp_request("tools/list", {}, bridge_dir)
        assert listed["tools"] == [
            {
                "name": "sys_session_get_info",
                "description": "Inspect the current session.",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]
        called = await asyncio.to_thread(
            claude_bridge._handle_mcp_request,
            "tools/call",
            {"name": "sys_session_get_info", "arguments": {"x": 1}},
            bridge_dir,
        )
        assert called.get("isError") is not True
        assert calls == [("sys_session_get_info", {"x": 1})]
        missing = claude_bridge._handle_mcp_request(
            "tools/call",
            {"name": "missing", "arguments": {}},
            bridge_dir,
        )
        assert missing["isError"] is True
    finally:
        bridge.close()


def test_muse_native_bridge_and_spec_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    bridge_dir = prepare_bridge_dir("conv-123")
    assert build_muse_native_spawn_env("conv-123") == {BRIDGE_DIR_ENV_VAR: str(bridge_dir)}
    assert native_input_ready("conv-123", None) is False

    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")
    coords = read_tmux_target(bridge_dir)
    assert coords is not None
    assert coords.socket == sock
    assert coords.target == "muse:0.0"
    assert native_input_ready("conv-123", None) is True

    spec_path = _materialize_muse_agent_spec(tmp_path)
    loaded = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    assert loaded["name"] == "muse-native-ui"
    assert loaded["executor"]["harness"] == "muse-native"

    launch = build_native_muse_launch(
        extra_args=["--provider", "echo"],
        which=lambda cmd: "/usr/local/bin/muse" if cmd == "muse" else None,
    )
    assert launch.argv == ["/usr/local/bin/muse", "--provider", "echo"]


async def test_muse_native_executor_delegates_to_tmux_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    injected: list[tuple[Path, str]] = []
    interrupted: list[Path] = []
    monkeypatch.setattr(
        "omnigent.inner.muse_native_executor.inject_user_message",
        lambda bridge_dir, *, content, timeout_s=30.0: injected.append((bridge_dir, content)),
    )
    monkeypatch.setattr(
        "omnigent.inner.muse_native_executor.inject_interrupt",
        lambda bridge_dir: interrupted.append(bridge_dir),
    )

    executor = MuseNativeExecutor(bridge_dir=tmp_path)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello muse"}],
            tools=[],
            system_prompt="",
        )
    ]
    assert events == [TurnComplete(response=None)]
    assert injected == [(tmp_path, "hello muse")]
    assert await executor.enqueue_session_message("k", "steer") is True
    assert injected[-1] == (tmp_path, "steer")
    assert await executor.interrupt_session("k") is True
    assert interrupted == [tmp_path]


async def test_msp_client_initialize_reads_schema_and_declares_no_user_input_dialogs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MspClient.__new__(MspClient)
    client._label = "muse"
    client._proc = SimpleNamespace()
    client.fingerprint = None
    client.host_version = None
    requests: list[dict[str, Any]] = []

    async def request(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del kwargs
        assert method == "initialize"
        requests.append(params)
        return {"schema": {"fingerprint": "schema-fingerprint"}, "serverInfo": {"version": "1.0"}}

    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "notify", lambda method, params=None: None)
    monkeypatch.setattr(
        "omnigent.inner.muse.msp_client._proc.refresh_process_tree", lambda proc: None
    )

    await client._initialize(
        1.0,
        client_name="omnigent_muse",
        client_version="1.0",
        client_title=None,
        requested_capabilities=("sessionMcp",),
    )

    capabilities = requests[0]["capabilities"]
    assert capabilities["userInputDialogs"] is False
    assert capabilities["requestedCapabilities"] == ["sessionMcp"]
    assert client.fingerprint == "schema-fingerprint"
    assert client.host_version == "1.0"


async def test_msp_client_set_model_uses_wire_model_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MspClient.__new__(MspClient)
    commands: list[tuple[str, dict[str, Any]]] = []

    async def command(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del kwargs
        commands.append((method, params))
        return {"status": "accepted"}

    monkeypatch.setattr(client, "command", command)

    await client.set_model("sess-1", "muse-spark")

    assert commands == [
        (
            "session/setModel",
            {"sessionId": "sess-1", "model": {"modelId": "muse-spark"}},
        )
    ]


async def test_msp_client_send_turn_returns_authoritative_ack_turn_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MspClient.__new__(MspClient)
    client._proc = SimpleNamespace()

    async def command(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del params, kwargs
        assert method == "turn/start"
        return {"status": "accepted", "turnId": "server-turn"}

    monkeypatch.setattr(client, "command", command)
    monkeypatch.setattr(client, "_start_turn_tracking", lambda turn_id: None)
    monkeypatch.setattr(client, "_stop_turn_tracking", lambda turn_id=None: None)
    monkeypatch.setattr(
        "omnigent.inner.muse.msp_client._proc.refresh_process_tree", lambda proc: None
    )

    assert await client.send_turn("sess-1", [{"type": "text", "text": "hello"}]) == "server-turn"


def test_msp_client_translates_nested_session_token_usage() -> None:
    event = MspClient._translate_notification(
        "sess-1",
        "turn-1",
        "session/tokenUsage",
        {
            "sessionId": "sess-1",
            "turnId": "turn-1",
            "promptTokens": 11,
            "totalTokens": 18,
            "usage": {"inputTokens": 13, "outputTokens": 7},
        },
    )

    assert event is not None
    assert event.prompt_tokens == 11
    assert event.output_tokens == 7
    assert event.total_tokens == 18


async def test_msp_transport_turn_usage_reads_wire_token_shape() -> None:
    class WireStream:
        def __enter__(self) -> WireStream:
            return self

        def __exit__(self, *exc_info: object) -> None:
            del exc_info

        async def follow(self, turn_id: str) -> AsyncIterator[object]:
            assert turn_id == "turn-1"
            yield MspTurnCompleted(
                session_id="sess-1",
                turn_id="turn-1",
                terminal="completed",
                usage={
                    "inputTokens": 11,
                    "outputTokens": 7,
                    "cachedTokens": 2,
                    "reasoningTokens": 3,
                },
            )

    class WireClient:
        async def send_turn(self, *args: Any, **kwargs: Any) -> str:
            del args, kwargs
            return "turn-1"

        def open_stream(self, session_id: str) -> WireStream:
            assert session_id == "sess-1"
            return WireStream()

    transport = MspTransport(client=WireClient())
    events = [
        event
        async for event in transport.run_turn(
            "sess-1", parts=[MuseTextInput("hello")], reasoning_effort=None
        )
    ]

    finished = events[-1]
    assert isinstance(finished, MuseTurnFinished)
    assert finished.usage == {
        "inputTokens": 11,
        "outputTokens": 7,
        "cachedTokens": 2,
        "reasoningTokens": 3,
    }


def test_msp_transport_approval_uses_wire_shape_and_normalizes_decisions() -> None:
    raw = {
        "approvalId": "approval-1",
        "sessionId": "sess-1",
        "turnId": "turn-1",
        "toolName": "shell",
        "rawArgs": '{"command":"ls"}',
        "currentRequirementId": {"approvalId": "approval-1", "sourceIndex": 0},
        "availableChoices": [
            {
                "choiceId": "allow-session",
                "label": "Allow for session",
                "decision": "approvedForSession",
                "scope": "session",
            },
            {
                "choiceId": "deny-once",
                "label": "Deny",
                "decision": "denied",
                "scope": "once",
            },
            {
                "choiceId": "allow-once",
                "label": "Allow once",
                "decision": "approved",
                "scope": "once",
            },
        ],
    }

    transport = MspTransport()
    event = transport._approval(
        MspApprovalRequested(session_id="sess-1", approval_id="approval-1", raw=raw)
    )

    assert event.tool_name == "shell"
    assert event.arguments == '{"command":"ls"}'
    assert [(choice.choice_id, choice.decision, choice.scope) for choice in event.choices] == [
        ("allow-session", "allow", "session"),
        ("deny-once", "deny", "once"),
        ("allow-once", "allow", "once"),
    ]
    assert transport._approval_requirements[("sess-1", "approval-1")] == {
        "approvalId": "approval-1",
        "sourceIndex": 0,
    }


def test_msp_transport_compaction_item_uses_terminal_compaction_facts() -> None:
    item = {
        "itemId": "item-1",
        "kind": "compaction",
        "status": "completed",
        "outcome": "compacted",
        "fallbackText": "Compacted earlier context",
        "tokensAfter": 4200,
    }

    event = MspTransport()._item(MspItemUpdate("completed", item))

    assert event == MuseCompactionCompleted("Compacted earlier context", 4200)
    assert MspTransport()._item(MspItemUpdate("completed", {**item, "outcome": "failed"})) is None


async def test_muse_executor_surfaces_compaction_before_turn_completion() -> None:
    transport = _FakeMuseTransport(
        [
            MuseCompactionCompleted("Compacted earlier context", 4200),
            MuseTextDelta("ok"),
            MuseTurnFinished("t-1", "completed"),
        ]
    )
    executor = MuseExecutor(lambda: transport, model="muse-spark")

    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            system_prompt="",
        )
    ]

    compaction = next(event for event in events if isinstance(event, CompactionComplete))
    assert compaction.summary == "Compacted earlier context"
    assert compaction.token_count == 4200
    assert compaction.model == "muse-spark"
    assert compaction.compacted_messages is None
    assert events.index(compaction) < len(events) - 1
    assert isinstance(events[-1], TurnComplete)


async def test_msp_transport_acks_only_approval_presentation_requests() -> None:
    assert await MspTransport._server_request_handler("approval/request", {}) == {}
    with pytest.raises(MspError) as exc_info:
        await MspTransport._server_request_handler("userInput/request", {})
    assert exc_info.value.kind == "method_not_found"


async def test_muse_executor_policy_decisions_pick_least_privileged_wire_choice() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    executor._transport = transport
    choices = (
        MuseApprovalChoice("allow-session", "Allow for session", "allow", "session"),
        MuseApprovalChoice("deny-once", "Deny", "deny", "once"),
        MuseApprovalChoice("allow-once", "Allow once", "allow", "once"),
    )
    event = MuseApprovalRequested(
        approval_id="approval-1",
        tool_name="shell",
        arguments={"command": "ls"},
        choices=choices,
    )

    for action, expected_choice in (
        ("POLICY_ACTION_ALLOW", "allow-once"),
        ("POLICY_ACTION_DENY", "deny-once"),
    ):

        async def evaluator(
            phase: str, payload: dict[str, Any], *, action: str = action
        ) -> object:
            del payload
            assert phase == "PHASE_TOOL_CALL"
            return SimpleNamespace(action=action)

        executor._policy_evaluator = evaluator
        await executor._resolve_approval("sess-1", event)
        assert transport.approval_decisions[-1] == ("sess-1", "approval-1", expected_choice)


async def test_real_muse_serve_echo_round_trip(tmp_path: Path) -> None:
    muse_bin = shutil.which("muse") or str(Path.home() / ".local" / "bin" / "muse")
    if not Path(muse_bin).is_file():
        pytest.skip("muse CLI not installed locally")
    transport = await MspTransport.spawn(
        executable=muse_bin,
        cwd=str(tmp_path),
        provider="echo",
    )
    try:
        session_id = await transport.start_session(
            workspace_root=str(tmp_path),
            model=None,
            approval_mode="onRequest",
        )
        assert transport.active_provider == "echo"
        events = [
            event
            async for event in transport.run_turn(
                session_id,
                parts=[MuseTextInput("ping from omnigent")],
                reasoning_effort=None,
            )
        ]
        reply = "".join(e.text for e in events if isinstance(e, MuseTextDelta))
        assert "ping from omnigent" in reply
        assert isinstance(events[-1], MuseTurnFinished)
        assert events[-1].state == "completed"
    finally:
        await transport.close()


# ---------------------------------------------------------------------------
# Executor/content-validation and lifecycle edge coverage
# ---------------------------------------------------------------------------


def test_muse_redact_scrubs_env_credentials_and_key_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner.muse.muse_executor import _redact

    monkeypatch.setenv("META_API_KEY", "meta-secret-token-value")
    text = "key is meta-secret-token-value and sk_live_0123456789abcd here"
    redacted = _redact(text)
    assert "meta-secret-token-value" not in redacted
    assert "sk_live_0123456789abcd" not in redacted
    assert "[REDACTED]" in redacted
    # Short values are not treated as credentials.
    monkeypatch.setenv("META_API_KEY", "short")
    assert _redact("uses short fine") == "uses short fine"


def test_muse_sanitize_filename_strips_paths_and_controls() -> None:
    from omnigent.inner.muse.muse_executor import _sanitize_filename

    assert _sanitize_filename("/etc/passwd") == "passwd"
    assert _sanitize_filename("a\\b\\c.txt") == "c.txt"
    assert _sanitize_filename(None) == "attachment"
    assert _sanitize_filename("///") == "attachment"
    assert _sanitize_filename("..") == "attachment"
    assert _sanitize_filename('bad"name') == "bad_name"
    assert _sanitize_filename("x" * 200) == "x" * 128
    assert _sanitize_filename("nul\x00name") == "nulname"


def test_muse_parse_base64_data_uri_validation() -> None:
    from omnigent.inner.muse.muse_executor import _parse_base64_data_uri

    def parse(uri: str, block: str = "input_file") -> None:
        _parse_base64_data_uri(uri, block_type=block, max_bytes=64)

    with pytest.raises(ValueError, match="base64 data URI"):
        parse("https://example.com/x.png")
    with pytest.raises(ValueError, match="missing ','"):
        parse("data:image/png;base64")
    with pytest.raises(ValueError, match="missing media type"):
        parse("data:;,AA==")
    with pytest.raises(ValueError, match="invalid media type"):
        parse("data:BAD TYPE;base64,AA==")
    with pytest.raises(ValueError, match="must be base64"):
        parse("data:image/png,AA==")
    with pytest.raises(ValueError, match="data is empty"):
        parse("data:image/png;base64,   ")
    with pytest.raises(ValueError, match="exceeds the 64 byte limit"):
        parse("data:text/plain;base64," + "QUJD" * 40)
    with pytest.raises(ValueError, match="invalid base64"):
        parse("data:text/plain;base64,!!!notb64!!!")
    media_type, raw, encoded = _parse_base64_data_uri(
        "data:text/plain;base64,aGVsbG8=", block_type="input_file", max_bytes=64
    )
    assert media_type == "text/plain"
    assert raw == b"hello"
    assert encoded == "aGVsbG8="


def test_muse_translate_content_blocks_rejects_malformed() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    translate = executor._translate_content_blocks

    with pytest.raises(ValueError, match="string or list"):
        translate(42, attachment_budget=[0])
    with pytest.raises(ValueError, match="must be an object"):
        translate(["not-a-dict"], attachment_budget=[0])
    with pytest.raises(ValueError, match="'text' must be a string"):
        translate([{"type": "input_text", "text": 5}], attachment_budget=[0])
    with pytest.raises(ValueError, match="missing a resolved 'image_url'"):
        translate([{"type": "input_image"}], attachment_budget=[0])
    with pytest.raises(ValueError, match="missing a resolved 'file_data'"):
        translate([{"type": "input_file"}], attachment_budget=[0])
    with pytest.raises(ValueError, match="Unsupported image media type"):
        translate(
            [{"type": "input_image", "image_url": "data:image/bmp;base64,AA=="}],
            attachment_budget=[0],
        )
    with pytest.raises(ValueError, match="NUL bytes"):
        translate(
            [{"type": "input_file", "file_data": "data:text/plain;base64,AABi"}],
            attachment_budget=[0],
        )
    with pytest.raises(ValueError, match="not valid UTF-8"):
        translate(
            [{"type": "input_file", "file_data": "data:text/plain;base64,/w=="}],
            attachment_budget=[0],
        )
    with pytest.raises(ValueError, match="Unsupported file media type"):
        translate(
            [{"type": "input_file", "file_data": "data:application/pdf;base64,AA=="}],
            attachment_budget=[0],
        )
    with pytest.raises(ValueError, match="Unsupported Muse attachment"):
        translate([{"type": "input_audio"}], attachment_budget=[0])
    with pytest.raises(ValueError, match="unknown"):
        translate([{"notype": True}], attachment_budget=[0])
    # Empty content translates to a single empty text part.
    assert translate([], attachment_budget=[0]) == [MuseTextInput("")]


def test_muse_attachment_budget_overflow() -> None:
    from omnigent.inner.muse.muse_executor import (
        MAX_TOTAL_ATTACHMENT_BYTES,
        _ContentValidationError,
    )

    with pytest.raises(_ContentValidationError, match="per-turn limit"):
        MuseExecutor._consume_attachment_budget([MAX_TOTAL_ATTACHMENT_BYTES], 1)


def test_muse_static_part_helpers() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())

    assert executor._latest_user_index([{"role": "assistant", "content": "a"}]) is None
    assert (
        executor._latest_user_index(
            [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]
        )
        == 0
    )
    assert executor._latest_user_parts(
        [{"role": "nope"}, {"role": "assistant", "content": "a"}]
    ) == [MuseTextInput("")]

    assert executor._prepend_system_prompt([MuseTextInput("u")], "") == [MuseTextInput("u")]
    assert executor._prepend_system_prompt([MuseTextInput("")], "sys") == [MuseTextInput("sys")]
    assert executor._prepend_system_prompt([MuseImageInput("image/png", "AA==")], "sys") == [
        MuseTextInput("sys"),
        MuseImageInput("image/png", "AA=="),
    ]

    assert executor._arguments({"a": 1}) == {"a": 1}
    assert executor._arguments('{"b": 2}') == {"b": 2}
    assert executor._arguments("[1,2]") == {"value": [1, 2]}
    assert executor._arguments("not json") == {"raw": "not json"}
    assert executor._arguments(7) == {"value": 7}
    assert executor._arguments(None) == {}


def test_muse_usage_and_choice_helpers() -> None:
    assert MuseExecutor._usage({}) is None
    assert MuseExecutor._usage({"inputTokens": 3, "outputTokens": 4}) == {
        "input_tokens": 3,
        "output_tokens": 4,
        "total_tokens": 7,
    }
    usage = MuseExecutor._usage({"cachedTokens": 5, "reasoningTokens": 6, "inputTokens": True})
    assert usage == {"cache_read_input_tokens": 5, "reasoning_tokens": 6}

    choices = (
        MuseApprovalChoice("a", "A", "allow", "session"),
        MuseApprovalChoice("b", "B", "allow", "once"),
        MuseApprovalChoice("c", "C", "deny", "once"),
    )
    assert MuseExecutor._choice(choices, "allow").choice_id == "b"
    assert MuseExecutor._choice(choices, "deny").choice_id == "c"
    assert MuseExecutor._choice(choices, "other") is None


def test_muse_format_auth_error_variants() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    assert executor._format_auth_error("other") is None
    executor._provider = "meta"
    assert "muse login" in executor._format_auth_error("authRequired")
    executor = MuseExecutor(lambda: _FakeMuseTransport(), provider="echo")
    assert "no credentials" in executor._format_auth_error("authRequired")
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    assert "credentials" in executor._format_auth_error("authRequired")
    executor._active_provider = "echo"
    executor._provider = "meta"
    assert "configured for meta" in executor._format_auth_error("authRequired")


def test_muse_conversation_replay_parts() -> None:
    png = base64.b64encode(b"img").decode()
    parts = MuseExecutor._conversation_replay_parts(
        [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": [{"type": "input_text", "text": "answer"}]},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "look"},
                    {"type": "input_image", "image_url": f"data:image/png;base64,{png}"},
                ],
            },
            {"role": "skipped"},
            "not-a-dict",
        ],
        "system rules",
    )
    text = parts[0].text
    assert text.startswith("system rules")
    assert "[image attachment #1: image/png]" in text
    transcript = json.loads(text.rsplit("\n\n", 1)[-1])
    assert [row["role"] for row in transcript] == ["user", "assistant", "user", "skipped"]
    assert isinstance(parts[1], MuseImageInput)

    with pytest.raises(ValueError, match="Cannot replay"):
        MuseExecutor._conversation_replay_parts(
            [{"role": "user", "content": [{"type": "input_audio"}]}], ""
        )


async def test_muse_executor_resolve_approval_no_transport() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    with pytest.raises(MuseTransportError, match="before transport startup"):
        await executor._resolve_approval("s", MuseApprovalRequested("a-1", "shell", {}, ()))


async def test_muse_executor_ask_user_fallback_order() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    executor._transport = _FakeMuseTransport()
    choices = (
        MuseApprovalChoice("a", "Allow", "allow", "once"),
        MuseApprovalChoice("d", "Deny", "deny", "once"),
    )
    event = MuseApprovalRequested("a-1", "shell", {"command": "ls"}, choices)

    # No handlers: fail closed → deny.
    picked = await executor._ask_user(event, {})
    assert picked is not None and picked.choice_id == "d"

    # Boolean elicitation handler.
    executor._elicitation_handler = lambda name, args: _async_return(True)
    picked = await executor._ask_user(event, {})
    assert picked is not None and picked.choice_id == "a"
    executor._elicitation_handler = lambda name, args: _async_return(False)
    picked = await executor._ask_user(event, {})
    assert picked is not None and picked.choice_id == "d"

    # Choice handler wins when labels are unique.
    executor._elicitation_choice_handler = lambda name, args, labels: _async_return("Allow")
    picked = await executor._ask_user(event, {})
    assert picked is not None and picked.choice_id == "a"
    executor._elicitation_choice_handler = lambda name, args, labels: _async_return("missing")
    picked = await executor._ask_user(event, {})
    assert picked is None


async def _async_return(value: Any) -> Any:
    return value


async def test_muse_executor_resolve_approval_policy_failure_falls_back() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    executor._transport = transport

    async def bad_evaluator(phase: str, payload: dict[str, Any]) -> object:
        raise RuntimeError("policy blew up")

    executor._policy_evaluator = bad_evaluator
    choices = (MuseApprovalChoice("d", "Deny", "deny", "once"),)
    await executor._resolve_approval(
        "sess-1", MuseApprovalRequested("a-1", "shell", "raw", choices)
    )
    assert transport.approval_decisions == [("sess-1", "a-1", "d")]

    # No deny choice at all → hard failure.
    executor._policy_evaluator = None
    executor._elicitation_choice_handler = lambda name, args, labels: _async_return("missing")
    with pytest.raises(MuseTransportError, match="no usable deny choice"):
        await executor._resolve_approval(
            "sess-1",
            MuseApprovalRequested(
                "a-2", "shell", {}, (MuseApprovalChoice("a", "Allow", "allow"),)
            ),
        )


def test_muse_translate_tool_lifecycle_states() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())

    started = executor._translate_tool(MuseToolCall("c1", "shell", '{"command":"ls"}', "started"))
    assert isinstance(started, ToolCallRequest)
    assert started.metadata["call_id"] == "c1"
    # Repeated in-progress updates do not duplicate the request.
    assert executor._translate_tool(MuseToolCall("c1", "shell", {}, "inProgress")) is None

    done = executor._translate_tool(
        MuseToolCall("c1", "shell", {}, "completed", output="result", duration_ms=3.0)
    )
    assert isinstance(done, ToolCallComplete)
    assert done.status == ToolCallStatus.SUCCESS
    assert done.result == "result"

    assert (
        executor._translate_tool(MuseToolCall("c2", "t", {}, "rejected")).status
        == ToolCallStatus.BLOCKED
    )
    assert (
        executor._translate_tool(MuseToolCall("c3", "t", {}, "timedOut")).status
        == ToolCallStatus.ERROR
    )
    assert (
        executor._translate_tool(MuseToolCall("c4", "t", {}, "cancelled")).status
        == ToolCallStatus.CANCELLED
    )
    assert executor._translate_tool(MuseToolCall("c5", "t", {}, "mystery")) is None


async def test_muse_executor_run_turn_edge_paths() -> None:
    # Invalid reasoning effort override → terminal error event.
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(extra={"reasoning_effort": "bogus"}),
        )
    ]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].preserve_session is True

    # Valid override flows to the transport.
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    recorded: list[str | None] = []

    async def run_turn(
        session_id: str, *, parts: Any, reasoning_effort: str | None
    ) -> AsyncIterator[MuseEvent]:
        recorded.append(reasoning_effort)
        yield MuseTurnFinished("t-1", "completed")

    transport.run_turn = run_turn  # type: ignore[method-assign]
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(extra={"reasoning_effort": "high"}),
        )
    ]
    assert recorded == ["high"]
    assert isinstance(events[-1], TurnComplete)


async def test_muse_executor_model_switch_blocked_during_turn() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport, model="muse-spark")
    executor._transport = transport
    executor._session_id = "sess-1"
    executor._turn_in_progress = True

    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="muse-glimmer"),
        )
    ]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert "while a turn is active" in events[0].message


async def test_muse_executor_terminal_states() -> None:
    # Cancelled turn → TurnCancelled.
    transport = _FakeMuseTransport([MuseTurnFinished("t-1", "cancelled", error="stop")])
    executor = MuseExecutor(lambda: transport)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[0], TurnCancelled)

    # authRequired failure → non-retryable ExecutorError with provider hint.
    transport = _FakeMuseTransport([MuseTurnFinished("t-1", "failed", error_kind="authRequired")])
    executor = MuseExecutor(lambda: transport, provider="echo")
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[-1], ExecutorError)
    assert events[-1].retryable is False
    assert "no credentials" in events[-1].message

    # Stream ends without terminal event → error.
    transport = _FakeMuseTransport([MuseTextDelta("partial")])
    executor = MuseExecutor(lambda: transport)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[-1], ExecutorError)
    assert "without a terminal turn event" in events[-1].message


async def test_muse_executor_transport_error_paths() -> None:
    class DeadTransport(_FakeMuseTransport):
        async def run_turn(self, *args: Any, **kwargs: Any) -> AsyncIterator[MuseEvent]:
            raise MuseTransportError("host died", transport_dead=True, retryable=True)
            yield  # pragma: no cover

    transport = DeadTransport()
    executor = MuseExecutor(lambda: transport)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[-1], ExecutorError)
    assert events[-1].retryable is True
    assert executor._session_id is None
    assert transport.closed is True

    class FlakyTransport(_FakeMuseTransport):
        async def run_turn(self, *args: Any, **kwargs: Any) -> AsyncIterator[MuseEvent]:
            raise RuntimeError("unexpected")
            yield  # pragma: no cover

    executor = MuseExecutor(lambda: FlakyTransport())
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[-1], ExecutorError)
    assert "Muse turn failed" in events[-1].message


async def test_muse_executor_session_start_failure() -> None:
    class FailingTransport(_FakeMuseTransport):
        async def start_session(self, **kwargs: Any) -> str:
            raise RuntimeError("cannot spawn")

    transport = FailingTransport()
    executor = MuseExecutor(lambda: transport)
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[-1], ExecutorError)
    assert "Muse startup failed" in events[-1].message
    assert transport.closed is True


async def test_muse_executor_replays_history_after_transport_loss() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    executor._needs_replay = True
    events = [
        event
        async for event in executor.run_turn(
            messages=[
                {"role": "user", "content": "earlier question"},
                {"role": "assistant", "content": "earlier answer"},
                {"role": "user", "content": "latest"},
            ],
            tools=[],
            system_prompt="sys",
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    parts = transport.turns[0]
    assert "restarted after its transport was lost" in parts[0].text
    transcript = json.loads(parts[0].text.rsplit("\n\n", 1)[-1])
    assert len(transcript) == 3


async def test_muse_executor_enqueue_and_interrupt_edges() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    # Nothing active → both return False.
    assert await executor.enqueue_session_message("k", "hi") is False
    assert await executor.interrupt_session("k") is False

    executor._transport = transport
    executor._session_id = "sess-1"
    executor._active_turn_id = "turn-1"
    # Unforwardable content → False without steering.
    assert await executor.enqueue_session_message("k", [{"type": "input_audio"}]) is False

    class SteerDead(_FakeMuseTransport):
        async def steer_turn(self, *args: Any, **kwargs: Any) -> bool:
            raise MuseTransportError("dead", transport_dead=True)

        async def interrupt_turn(self, *args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("gone")

    dead = SteerDead()
    executor._transport = dead
    assert await executor.enqueue_session_message("k", "steer me") is False
    assert dead.closed is True
    executor._transport = dead
    executor._session_id = "sess-1"
    executor._active_turn_id = "turn-1"
    assert await executor.interrupt_session("k") is False


async def test_muse_executor_close_and_noop_close_session() -> None:
    transport = _FakeMuseTransport()
    executor = MuseExecutor(lambda: transport)
    await executor.close_session("anything")  # no-op, must not raise
    executor._transport = transport
    executor._session_id = "sess-1"
    await executor.close()
    await executor.close()  # idempotent
    assert transport.closed is True
    assert executor._session_id is None
    with pytest.raises(MuseTransportError, match="closed"):
        await executor._ensure_session(None)


async def test_muse_executor_capability_flags() -> None:
    executor = MuseExecutor(lambda: _FakeMuseTransport())
    assert executor.supports_streaming() is True
    assert executor.supports_tool_calling() is True
    assert executor.handles_tools_internally() is True
    assert executor.supports_live_message_queue() is True


# ---------------------------------------------------------------------------
# muse_harness spawn-env and executor construction
# ---------------------------------------------------------------------------


def test_muse_passthrough_names_validation() -> None:
    from omnigent.inner.muse_harness import _passthrough_names

    assert _passthrough_names(None) == ()
    assert _passthrough_names(["A_B", "C"]) == ("A_B", "C")
    with pytest.raises(TypeError, match="must be a list"):
        _passthrough_names("A_B")
    with pytest.raises(ValueError, match="invalid environment-variable"):
        _passthrough_names(["ok", "bad name"])


def test_build_muse_spawn_env_respects_ambient_and_edges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.inner.muse_harness import build_muse_spawn_env

    for var in (
        "HARNESS_MUSE_MODEL",
        "HARNESS_MUSE_CWD",
        "HARNESS_MUSE_OS_ENV",
        "HARNESS_MUSE_ENV_PASSTHROUGH",
        "OMNIGENT_MUSE_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    # Ambient env wins over spec values: the key is left out of the spawn
    # env so the process-inherited value applies.
    monkeypatch.setenv("HARNESS_MUSE_MODEL", "ambient-model")
    spec = SimpleNamespace(
        executor=SimpleNamespace(model="spec-model", config={}),
        os_env=None,
    )
    assert "HARNESS_MUSE_MODEL" not in build_muse_spawn_env(spec)
    # Spec without executor falls back to spec.model.
    monkeypatch.delenv("HARNESS_MUSE_MODEL")
    assert (
        build_muse_spawn_env(SimpleNamespace(executor=None, model="top-model"))[
            "HARNESS_MUSE_MODEL"
        ]
        == "top-model"
    )


def test_build_muse_executor_constructs_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import muse_harness

    for var in (
        "HARNESS_MUSE_CWD",
        "OMNIGENT_RUNNER_WORKSPACE",
        "HARNESS_MUSE_APPROVAL_MODE",
        "HARNESS_MUSE_PROVIDER",
        "HARNESS_MUSE_REASONING_EFFORT",
        "HARNESS_MUSE_TURN_IDLE_TIMEOUT",
        "HARNESS_MUSE_OS_ENV",
        "HARNESS_MUSE_ENV_PASSTHROUGH",
        "HARNESS_MUSE_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HARNESS_MUSE_CWD", "/tmp/ws")
    monkeypatch.setattr(muse_harness.MuseSandbox, "resolve", lambda *a, **k: None)
    executor = muse_harness._build_muse_executor()
    assert isinstance(executor, MuseExecutor)
    assert executor._cwd == "/tmp/ws"
    assert executor._provider is None


def test_muse_native_harness_create_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner.muse_native_harness import _build_muse_native_executor, create_app

    app = create_app()
    assert app is not None
    monkeypatch.setenv(BRIDGE_DIR_ENV_VAR, str(tmp_path))
    assert isinstance(_build_muse_native_executor(), MuseNativeExecutor)


def test_muse_native_executor_env_and_capability_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner.muse_native_executor import _bridge_dir_from_env

    executor = MuseNativeExecutor(bridge_dir=tmp_path)
    assert executor.supports_streaming() is False
    assert executor.supports_live_message_queue() is True

    monkeypatch.delenv(BRIDGE_DIR_ENV_VAR, raising=False)
    with pytest.raises(RuntimeError, match="MUSE_NATIVE_BRIDGE_DIR"):
        _bridge_dir_from_env()
    monkeypatch.setenv(BRIDGE_DIR_ENV_VAR, "  ")
    with pytest.raises(RuntimeError):
        _bridge_dir_from_env()
    monkeypatch.setenv(BRIDGE_DIR_ENV_VAR, str(tmp_path))
    assert _bridge_dir_from_env() == tmp_path
    assert MuseNativeExecutor()._bridge_dir == tmp_path


async def test_muse_native_executor_failure_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("tmux gone")

    monkeypatch.setattr("omnigent.inner.muse_native_executor.inject_user_message", boom)
    monkeypatch.setattr("omnigent.inner.muse_native_executor.inject_interrupt", boom)
    executor = MuseNativeExecutor(bridge_dir=tmp_path)

    # No user text → error event.
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "assistant", "content": "a"}], tools=[], system_prompt=""
        )
    ]
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)

    # Inject failure → ExecutorError and False returns.
    events = [
        event
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[], system_prompt=""
        )
    ]
    assert isinstance(events[0], ExecutorError)
    assert await executor.enqueue_session_message("k", "steer") is False
    assert await executor.interrupt_session("k") is False
    # Empty steering content → False without calling inject.
    assert await executor.enqueue_session_message("k", [{"type": "x"}]) is False


def test_muse_native_executor_content_to_text(tmp_path: Path) -> None:
    from omnigent.inner.muse_native_executor import _content_to_text, _latest_user_text

    assert _content_to_text("plain", tmp_path) == "plain"
    assert _content_to_text(None, tmp_path) == ""
    assert _content_to_text([{"type": "input_text", "text": "hello"}], tmp_path) == "hello"
    blocks = [
        {"type": "input_text", "text": "see file"},
        {"not": "dict"},
        {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
    ]
    text = _content_to_text(blocks, tmp_path)
    assert "see file" in text
    assert (
        _latest_user_text(
            [{"role": "assistant", "content": "a"}, {"role": "user", "content": "u"}],
            tmp_path,
        )
        == "u"
    )
    assert _latest_user_text([{"role": "assistant", "content": "a"}], tmp_path) == ""


# ---------------------------------------------------------------------------
# omnigent_mcp edges
# ---------------------------------------------------------------------------


def test_omnigent_mcp_servers_conversion_filters() -> None:
    from omnigent.inner.muse.omnigent_mcp import _to_msp_mcp_servers

    servers = _to_msp_mcp_servers(
        {
            "mcpServers": {
                "good": {
                    "command": "relay",
                    "args": ["--flag", 7],
                    "env": {"A": 1},
                },
                "no_command": {"args": []},
                "not_dict": "nope",
                5: {"command": "x"},
            }
        }
    )
    assert list(servers) == ["good"]
    assert servers["good"]["args"] == ["--flag", "7"]
    assert servers["good"]["env"] == {"A": "1"}
    assert _to_msp_mcp_servers({"mcpServers": "nope"}) == {}
    assert _to_msp_mcp_servers({}) == {}


def test_omnigent_mcp_disabled_and_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = OmnigentMuseMcp()
    # Kill-switch: cached empty surface.
    monkeypatch.setenv("OMNIGENT_MUSE_MCP", "0")
    assert (
        bridge.session_start_servers(
            tools=[{"name": "t"}],
            tool_executor=lambda n, a: None,
            loop=None,
        )
        == {}
    )
    # Not ready (no executor / no tools): uncached, retried later.
    monkeypatch.delenv("OMNIGENT_MUSE_MCP")
    bridge2 = OmnigentMuseMcp()
    assert (
        bridge2.session_start_servers(tools=[{"name": "t"}], tool_executor=None, loop=None) == {}
    )
    assert bridge2._servers is None
    assert (
        bridge2.session_start_servers(tools=[], tool_executor=lambda n, a: None, loop=None) == {}
    )
    assert bridge2._servers is None


async def test_omnigent_mcp_setup_failure_caches_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = OmnigentMuseMcp()
    monkeypatch.delenv("OMNIGENT_MUSE_MCP", raising=False)

    import omnigent.harnesses.claude_native.bridge as claude_bridge_module

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("relay boom")

    monkeypatch.setattr(claude_bridge_module, "prepare_acp_mcp_bridge_dir", boom)
    servers = bridge.session_start_servers(
        tools=[{"name": "t"}],
        tool_executor=lambda n, a: None,
        loop=asyncio.get_running_loop(),
    )
    assert servers == {}
    assert bridge._servers == {}
    # update_tools / close with no relay are no-ops.
    bridge.update_tools([{"name": "t"}], lambda n, a: None)
    bridge.close()
