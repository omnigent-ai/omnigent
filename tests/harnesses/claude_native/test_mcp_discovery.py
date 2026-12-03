"""Target-view MCP discovery and refusal before terminal arguments are changed."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shlex
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent import mcp_disabled_servers as disabled
from omnigent.harnesses.claude_native import bridge, mcp_discovery
from omnigent.inner.os_env import OSEnvironment
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.inner.terminal import TerminalInstance
from tests._helpers.mcp_disabled_servers import isolate_claude_settings, write_mcp_inheritance

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_trust_tmp_bridge_parent")]


@pytest.fixture
def target_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    workspace = isolate_claude_settings(monkeypatch, tmp_path / "claude")
    write_mcp_inheritance({"inherit": False, "allow": ["kept"]})
    private = tmp_path / "terminal"
    private.mkdir()
    args = bridge.augment_claude_args(
        (), bridge_dir=tmp_path, workspace=workspace, defer_inherited_mcp_discovery=True
    )
    baseline = Path(args[args.index("--settings") + 1])
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=private / "socket",
        private_dir=private,
        os_env=Mock(spec=OSEnvironment, cwd=workspace),
        sandbox_policy=SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=[workspace],
            write_roots=[],
            write_files=[],
            allow_network=False,
        ),
        command="claude",
        args=list(args),
        env={
            "CLAUDE_CONFIG_DIR": "relative-config",
            "ANTHROPIC_AUTH_TOKEN": "private-value",
            "CLAUDE_CODE_CUSTOM_OAUTH_URL": "https://private-value.example.com",
        },
    )
    return instance, baseline


@pytest.mark.parametrize(
    "outcome", ["success", "error", "exit", "json", "hash", "version", "shape", "policy"]
)
async def test_finalization_uses_target_discovery_or_preserves_the_launch(
    tmp_path, monkeypatch, target_launch, outcome, caplog
):
    instance, baseline = target_launch
    original_args, original_settings = list(instance.args), baseline.read_bytes()
    observed = []

    async def probe(command, input_data, *, timeout, max_output):
        argv = shlex.split(command)
        assert argv[:5] == [sys.executable, "-I", "-B", "-m", mcp_discovery.__name__]
        assert "private-value" not in command
        assert argv[5:] == ["--stdin"]
        raw = input_data.encode("utf-8")
        request = json.loads(raw)
        assert request["cwd"] == str(instance.os_env.cwd)
        assert request["env"]["CLAUDE_CONFIG_DIR"] == "relative-config"
        assert request["env"]["CLAUDE_CODE_CUSTOM_OAUTH_URL"] == "configured"
        assert "private-value" not in raw.decode()
        assert "ANTHROPIC_AUTH_TOKEN" not in request["env"]
        assert request["allow"] == ["kept"]
        assert timeout == 15 and max_output == mcp_discovery._MAX_BYTES
        observed.append(request)
        document = {
            "version": 1,
            "request_sha256": hashlib.sha256(raw).hexdigest(),
            "denials": [{"serverName": "target-only"}],
        }
        if outcome == "hash":
            document["request_sha256"] = "wrong"
        elif outcome == "version":
            document["version"] = True
        elif outcome == "shape":
            document["denials"] = [{"serverName": "target-only", "unexpected": "private-value"}]
        elif outcome == "policy":
            write_mcp_inheritance({"inherit": False, "allow": []})
        return {
            "stdout": "private-value" if outcome == "json" else json.dumps(document),
            "stderr": "private-value",
            "exit_code": 1 if outcome == "exit" else 0,
            **({"error": "private-value"} if outcome == "error" else {}),
        }

    instance.os_env.shell_with_input = AsyncMock(side_effect=probe)
    host_read = Mock(side_effect=AssertionError("inherited discovery escaped to the host"))
    monkeypatch.setattr(disabled, "_claude_inherited_denials", host_read)
    generation = bridge.record_claude_settings_boundary(
        tmp_path, instance.args, claude_args_start=0
    )
    if outcome == "success":
        await bridge.finalize_claude_caller_settings(
            instance, bridge_dir=tmp_path, generation=generation
        )
        finalized = Path(instance.args[instance.args.index("--settings") + 1])
        assert finalized != baseline
        assert json.loads(finalized.read_bytes())["deniedMcpServers"] == [
            {"serverName": "target-only"}
        ]
    else:
        with pytest.raises(disabled.McpStrictModeError) as failure:
            await bridge.finalize_claude_caller_settings(
                instance, bridge_dir=tmp_path, generation=generation
            )
        assert "private-value" not in str(failure.value)
        assert instance.args == original_args
    assert baseline.read_bytes() == original_settings
    assert len(observed) == 1 and not list(instance.private_dir.iterdir())
    assert "private-value" not in caplog.text
    host_read.assert_not_called()
    instance.os_env.close.assert_not_called()


async def test_cancelled_discovery_drains_before_returning(tmp_path, target_launch):
    instance, baseline = target_launch
    original_args, original_settings = list(instance.args), baseline.read_bytes()
    started, release = asyncio.Event(), asyncio.Event()
    finished = []

    async def probe(command, input_data, **kwargs):
        assert shlex.split(command)[-1] == "--stdin"
        assert json.loads(input_data)["version"] == 1
        started.set()
        await release.wait()
        finished.append(True)
        return {"exit_code": 1}

    instance.os_env.shell_with_input = AsyncMock(side_effect=probe)
    generation = bridge.record_claude_settings_boundary(
        tmp_path, instance.args, claude_args_start=0
    )
    task = asyncio.create_task(
        bridge.finalize_claude_caller_settings(
            instance, bridge_dir=tmp_path, generation=generation
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not finished and not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert finished == [True] and not list(instance.private_dir.iterdir())
    assert instance.args == original_args and baseline.read_bytes() == original_settings


async def test_newly_strict_policy_cannot_fall_back_to_the_host(
    tmp_path, monkeypatch, target_launch
):
    from omnigent.mcp_inheritance import McpInheritance

    instance, baseline = target_launch
    original_args, original_settings = list(instance.args), baseline.read_bytes()
    monkeypatch.setattr(
        mcp_discovery, "resolve_mcp_inheritance", lambda _: McpInheritance(inherit=True)
    )
    host_read = Mock(side_effect=AssertionError("new strict policy used the host filesystem"))
    monkeypatch.setattr(disabled, "_claude_inherited_denials", host_read)
    generation = bridge.record_claude_settings_boundary(
        tmp_path, instance.args, claude_args_start=0
    )
    with pytest.raises(disabled.McpStrictModeError, match="launch context changed"):
        await bridge.finalize_claude_caller_settings(
            instance, bridge_dir=tmp_path, generation=generation
        )
    instance.os_env.shell_with_input.assert_not_called()
    host_read.assert_not_called()
    assert instance.args == original_args and baseline.read_bytes() == original_settings


async def test_readonly_scanner_uses_the_selected_config_and_returns_no_credentials(
    tmp_path, monkeypatch, target_launch, capsys
):
    instance, _ = target_launch
    config = instance.os_env.cwd / "target-config"
    config.mkdir()
    (config / "settings.json").write_text(
        json.dumps(
            {
                "allowedMcpServers": [{"serverName": "target-only"}],
                "env": {"ANTHROPIC_AUTH_TOKEN": "private-value"},
            }
        )
    )
    request = {
        "version": 1,
        "cwd": str(instance.os_env.cwd),
        "env": {"CLAUDE_CONFIG_DIR": "target-config"},
        "allow": ["kept"],
        "setting_sources": ["user"],
        "claude_args": [],
    }
    raw = json.dumps(request).encode()
    monkeypatch.setattr(sys, "argv", [mcp_discovery.__name__, "--stdin"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert mcp_discovery.main() == 0
    output = capsys.readouterr().out
    assert "private-value" not in output
    assert json.loads(output) == {
        "version": 1,
        "request_sha256": hashlib.sha256(raw).hexdigest(),
        "denials": [{"serverName": "target-only"}],
    }
