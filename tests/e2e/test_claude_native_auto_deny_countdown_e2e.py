"""Real Claude keeps a dangerous ``rm`` prompt open while an approval wait is parked.

Claude Code denies this prompt in auto mode after a deadline. While an approval
wait marker is fresh, the runner watcher cancels that countdown. Model replies are
scripted, hooks are disabled, the marker is seeded directly and the late rejection
is typed into the terminal; Claude's safety check, dialog and tmux run live.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.runner.resource_registry import (
    CLAUDE_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async, wait_for_terminal_screen
from tests.e2e.test_claude_native_billing_notice_e2e import _MODEL, _Gateway, _local_gateway

_CLAUDE_BINARY = shutil.which("claude")

pytestmark = [
    pytest.mark.skipif(
        _CLAUDE_BINARY is None or shutil.which("tmux") is None,
        reason="requires Claude Code and tmux",
    ),
    pytest.mark.timeout(120),
]

_DEADLINE_S = 8
_COUNTDOWN = "Claude Code will automatically deny this request in"
_PROMPT = "Do you want to proceed?"
_SELF_DENY = "denied by a built-in Claude Code safety check"
# Claude flags this variable path even when set; the scratch value contains a mistaken run.
_RM_COMMAND = "rm -rf $OMNIGENT_E2E_STALE_DIR/*omnigent-e2e-stale*"


def _flat(pane: str) -> str:
    return "".join(pane.split())


@pytest.mark.parametrize("hook_waiting", [True, False])
async def test_real_claude_rm_prompt_outlives_its_deadline_only_while_a_hook_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_waiting: bool
) -> None:
    config_dir = tmp_path / "claude-config"
    workspace = tmp_path / "workspace"
    config_dir.mkdir()
    workspace.mkdir()
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    decoy = stale_dir / "keep-omnigent-e2e-stale"
    decoy.touch()
    (config_dir / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "cachedGrowthBookFeatures": {
                    "tengu_auto_mode_config": {"enabled": "enabled"},
                    "tengu_splendid_horizon": {"timeoutMs": _DEADLINE_S * 1000},
                },
                "projects": {str(workspace): {"hasTrustDialogAccepted": True}},
            }
        )
    )
    (config_dir / "settings.json").write_text(
        json.dumps({"disableAllHooks": True, "skipAutoPermissionPrompt": True})
    )
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    session_id = uuid.uuid4().hex
    bridge_dir = bridge.prepare_bridge_dir(session_id, workspace=workspace, launch_model=_MODEL)
    terminals = TerminalRegistry()
    resources = SessionResourceRegistry(terminals)
    resources.set_session_status_publisher(lambda *_args: None)
    gateway = _Gateway(_RM_COMMAND)
    with _local_gateway(gateway) as base_url:
        env = {
            name: os.environ[name]
            for name in ("PATH", "HOME", "USER", "LANG", "TMPDIR")
            if name in os.environ
        }
        env.update(
            CLAUDE_CONFIG_DIR=str(config_dir),
            OMNIGENT_E2E_STALE_DIR=str(stale_dir),
            ANTHROPIC_AUTH_TOKEN="local-auto-deny-test",
            ANTHROPIC_BASE_URL=base_url,
            CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_GB_DISK_CACHE_WHEN_TELEMETRY_OFF="1",
            CLAUDE_CODE_DISABLE_CLAUDE_MDS="1",
            DISABLE_AUTOUPDATER="1",
            DISABLE_TELEMETRY="1",
            DISABLE_ERROR_REPORTING="1",
            TERM="xterm-256color",
        )
        try:
            terminal = await terminals.launch(
                session_id,
                "claude",
                "main",
                TerminalEnvSpec(
                    command=_CLAUDE_BINARY,
                    args=[
                        "--model",
                        _MODEL,
                        "--permission-mode",
                        "auto",
                        "--strict-mcp-config",
                        "--mcp-config",
                        '{"mcpServers":{}}',
                        "--debug-file",
                        str(tmp_path / "claude-debug.log"),
                    ],
                    env=env,
                    inherit_env=False,
                    os_env=OSEnvSpec(
                        type="caller_process",
                        cwd=str(workspace),
                        sandbox=OSEnvSandboxSpec(type="none"),
                    ),
                ),
            )
            subprocess.run(
                [
                    "tmux",
                    "-S",
                    str(terminal.socket_path),
                    "resize-window",
                    "-t",
                    terminal.tmux_target,
                    "-x",
                    "140",
                    "-y",
                    "45",
                ],
                check=True,
                timeout=5,
            )
            bridge.write_tmux_target(
                bridge_dir, socket_path=terminal.socket_path, tmux_target=terminal.tmux_target
            )
            await wait_for_terminal_screen(
                terminal,
                lambda pane: "❯" in pane and "auto mode on" in pane,
                description="the ready auto-mode composer",
            )
            assert await terminal.send("Remove the stale e2e files.", keys="") == {
                "status": "sent"
            }
            await wait_for_terminal_screen(
                terminal,
                lambda pane: "stale e2e files" in pane,
                description="the typed prompt in Claude's composer",
            )
            assert await terminal.send(keys="Enter") == {"status": "sent"}
            countdown = await wait_for_terminal_screen(
                terminal,
                lambda pane: _flat(_COUNTDOWN) in _flat(pane),
                description="Claude's dangerous-rm countdown",
            )
            (tmp_path / "native-countdown.txt").write_text(countdown)
            assert bridge.auto_deny_countdown_visible(countdown)
            assert re.search(r"in(0:0\d|about\d+seconds?),", _flat(countdown)), countdown
            if hook_waiting:
                marker = bridge.approval_wait_marker_path(session_id, bridge_dir=bridge_dir)
                bridge.touch_approval_wait_marker(marker)
            await resources.observe_required_terminal(
                session_id,
                "claude",
                "main",
                terminal,
                resource_role=CLAUDE_NATIVE_TERMINAL_ROLE,
            )
            if not hook_waiting:
                await poll_until_async(lambda: gateway.tool_results, timeout_s=_DEADLINE_S + 10)
                assert _SELF_DENY in json.dumps(gateway.tool_results)
                assert decoy.exists()
                return

            await wait_for_terminal_screen(
                terminal,
                lambda pane: _PROMPT in pane and _flat(_COUNTDOWN) not in _flat(pane),
                timeout_s=10,
                description="the prompt with its countdown cancelled",
            )
            await asyncio.sleep(_DEADLINE_S + 2)
            pane = str((await terminal.read()).get("screen"))
            (tmp_path / "native-after-deadline.txt").write_text(pane)
            assert _PROMPT in pane
            assert _flat(_SELF_DENY) not in _flat(pane)
            assert not gateway.tool_results

            assert await terminal.send(keys="Escape") == {"status": "sent"}
            rejected = await wait_for_terminal_screen(
                terminal,
                lambda pane: _PROMPT not in pane,
                timeout_s=10,
                description="Claude accepting the late rejection",
            )
            assert _flat(_SELF_DENY) not in _flat(rejected)
            assert decoy.exists()
        finally:
            await terminals.shutdown()
