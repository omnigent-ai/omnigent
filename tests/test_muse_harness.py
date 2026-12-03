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
    ExecutorConfig,
    ExecutorError,
    TextChunk,
    TurnComplete,
)
from omnigent.inner.muse.msp_transport import MspTransport
from omnigent.inner.muse.muse_executor import (
    MuseEvent,
    MuseExecutor,
    MuseImageInput,
    MuseInputPart,
    MuseTextDelta,
    MuseTextInput,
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
        del session_id, approval_id, choice_id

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
