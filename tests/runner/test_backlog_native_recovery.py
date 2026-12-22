"""Receipt-bearing forwards recover reclaimed native terminals before delivery."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.runner import create_runner_app
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests._helpers.native_bridge import isolate_native_bridge_roots
from tests._helpers.polling import poll_until_async, wait_for_terminal_screen
from tests._helpers.providers import isolate_provider_resolution
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient, _sse
from tests.runner.helpers import NullServerClient


@pytest.mark.posix_only
async def test_backlog_stream_recovers_reclaimed_native_terminal_before_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_provider_resolution(monkeypatch, tmp_path / "config")
    isolate_native_bridge_roots(tmp_path / "bridges", monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server.example.test")
    monkeypatch.delenv("OMNIGENT_CLAUDE_LAUNCHER", raising=False)
    delivered = tmp_path / "delivered.txt"
    executable = tmp_path / "claude"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "if '--version' in sys.argv:\n"
        "    print('2.1.224 (Claude Code)')\n"
        "    sys.exit(0)\n"
        "print('❯', flush=True)\n"
        "for line in sys.stdin:\n"
        f"    with Path({str(delivered)!r}).open('a') as output:\n"
        "        output.write(line)\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", str(executable))
    session_id = "session_example"
    environment = OSEnvSpec(
        type="caller_process", cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none")
    )
    spec = AgentSpec(
        spec_version=1,
        name="native-worker",
        executor=ExecutorSpec(config={"harness": "claude-native"}),
        os_env=environment,
    )

    async def resolve(agent_id: str, conversation_id: str | None = None) -> AgentSpec:
        assert (agent_id, conversation_id) == ("agent_example", session_id)
        return spec

    class ServerClient(NullServerClient):
        async def get(self, url: str, **kwargs: Any):
            if url == f"/v1/sessions/{session_id}":
                return httpx.Response(
                    200,
                    json={
                        "id": session_id,
                        "agent_id": "agent_example",
                        "harness": "claude-native",
                        "workspace": str(tmp_path),
                    },
                )
            return await super().get(url, **kwargs)

    terminals = TerminalRegistry()
    reclaimed = await terminals.launch(
        session_id,
        "claude",
        "main",
        TerminalEnvSpec(command=str(executable), os_env=environment),
    )
    await terminals.close(session_id, "claude", "main")
    assert terminals.get(session_id, "claude", "main") is None

    class NativeHarnessClient(_ScriptedHarnessClient):
        @asynccontextmanager
        async def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any):
            terminal = terminals.get(session_id, "claude", "main")
            assert terminal is not None and await terminal.is_alive()
            target = bridge.read_tmux_target(bridge.bridge_dir_for_bridge_id(session_id))
            assert target is not None
            assert target["socket_path"] == str(terminal.socket_path)
            await wait_for_terminal_screen(
                terminal, lambda screen: "❯" in screen, description="fixture prompt"
            )
            content = json["content"]
            text = "".join(block.get("text", "") for block in content)
            assert await terminal.send(text) == {"status": "sent"}
            await poll_until_async(
                lambda: delivered.exists() and delivered.read_text().strip() == text, timeout_s=5
            )
            async with super().stream(method, url, json=json, timeout=timeout) as response:
                yield response

    harness = NativeHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "response_example"}}),
            _sse({"type": "response.completed", "response": {"id": "response_example"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        server_client=ServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminals,
        spec_resolver=resolve,
    )
    note = {**framework_text_notice_block("Read the waiting messages."), "context_id": "attempt"}
    async with _runner_client(app) as client:
        try:
            response = await client.post(
                f"/v1/sessions/{session_id}/events?stream=true",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "agent_example",
                    "content": [note, {"type": "input_text", "text": "continue the work"}],
                },
            )
            assert response.status_code == 200, response.text
            assert '"response.completed"' in response.text, response.text
            recovered = terminals.get(session_id, "claude", "main")
            assert recovered is not None and recovered is not reclaimed
            assert await recovered.is_alive()
            assert delivered.read_text().strip() == "continue the work"
            resource = await app.state.session_resource_registry.get_terminal_resource(
                session_id, "terminal_claude_main"
            )
            assert resource is not None and resource.metadata["running"] is True
        finally:
            await client.delete(f"/v1/sessions/{session_id}")
            await terminals.cleanup_conversation(session_id)
