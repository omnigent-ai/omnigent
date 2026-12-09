"""Cancelling a turn stops the runner-dispatched ``sys_os_shell`` command it started."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from omnigent.inner._proc import process_alive
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.runner import create_runner_app
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import (
    _BlockingHarnessClient,
    _FakeProcessManager,
    _runner_client,
    _sse,
)
from tests.runner.helpers import NullServerClient


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
@pytest.mark.parametrize("interrupted_during", ["command", "setup"])
async def test_interrupt_stops_the_running_shell_and_its_children(
    tmp_path: Path, interrupted_during: str
) -> None:
    harness = "claude-sdk"
    shell_pid, child_pid = tmp_path / "shell.pid", tmp_path / "child.pid"
    command = (
        f"echo $$ > {shlex.quote(str(shell_pid))}; "
        f"sleep 120 & echo $! > {shlex.quote(str(child_pid))}; wait"
    )
    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}),
        os_env=OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none")),
    )
    gate = asyncio.Event()
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_shell"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_shell"}}),
    ]
    harness_client = _BlockingHarnessClient(frames, gate)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    conv_id = f"cancel-shell-{harness}"
    registry = app.state.session_resource_registry
    lease_environment = registry.lease_tool_environment
    setup_entered, release_setup = asyncio.Event(), asyncio.Event()

    async def _blocked_lease(*args: Any, **kwargs: Any) -> Any:
        setup_entered.set()
        await release_setup.wait()
        return await lease_environment(*args, **kwargs)

    if interrupted_during == "setup":
        registry.lease_tool_environment = _blocked_lease
    try:
        async with _runner_client(app) as client:
            response = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "agent_id": "ag_cancel_shell",
                    "model": "test-agent",
                    "content": [{"type": "input_text", "text": "run it"}],
                    "harness": harness,
                },
            )
            assert response.status_code == 202
            await asyncio.wait_for(harness_client.post_seen.wait(), timeout=5)
            # The server forwards the harness's tool call to the runner's MCP endpoint.
            tool_call = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{conv_id}/mcp/execute",
                    json={
                        "method": "tools/call",
                        "params": {
                            "name": "sys_os_shell",
                            "arguments": {"command": command, "timeout": 300},
                        },
                    },
                    timeout=60,
                )
            )
            if interrupted_during == "setup":
                await asyncio.wait_for(setup_entered.wait(), timeout=20)
            else:
                await poll_until_async(
                    lambda: (
                        tool_call.done()
                        or (child_pid.exists() and bool(child_pid.read_text().strip()))
                    ),
                    timeout_s=20,
                )
            assert not tool_call.done(), tool_call.result().text
            pids = []
            if interrupted_during == "command":
                pids = [int(shell_pid.read_text()), int(child_pid.read_text())]
                assert all(process_alive(pid) for pid in pids)

            response = await client.post(
                f"/v1/sessions/{conv_id}/events", json={"type": "interrupt"}
            )
            assert response.status_code == 204
            release_setup.set()
            await poll_until_async(
                lambda: not any(process_alive(pid) for pid in pids), timeout_s=10
            )
            output = (await asyncio.wait_for(tool_call, timeout=15)).json()["result"]["output"]
            assert json.loads(output)["cancelled"] is True
            if interrupted_during == "setup":
                assert not shell_pid.exists()
            gate.set()
    finally:
        for pid_file in (shell_pid, child_pid):
            if pid_file.exists() and pid_file.read_text().strip():
                with suppress(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)
