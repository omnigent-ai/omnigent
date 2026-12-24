"""A claude-native session's /mcp panel disables, enables, and reconnects servers in place.

Drives the real stack: a host whose Claude config declares two user-scope stdio
servers, the production claude-native session with Claude Code running in its
pane, and the web /mcp panel. Each control types Claude Code's own inline
``/mcp`` command into that pane; nothing is restarted.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import runner_executable
from tests._helpers.host import isolated_host
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests.e2e_ui.chat.test_claude_skills_menu_terminal_parity import _host_command

_WORKING_SERVER = "docs"
# Exits at startup, so Claude Code cannot connect it.
_BROKEN_SERVER = "broken"
# Holds each state on screen for a recording; ordinary runs need only the waits.
_HOLD_MS = 1_500 if os.environ.get("OMNIGENT_E2E_RECORD_DIR") else 0
_STDIO_SERVER = """\
from mcp.server.fastmcp import FastMCP

server = FastMCP("docs")


@server.tool()
def lookup() -> str:
    \"\"\"Look up the shared document.\"\"\"
    return "the shared document"


server.run()
"""


def _seed_claude_config(config_dir: Path, server_script: Path) -> Path:
    """Declare one working and one broken user-scope stdio server for Claude Code."""
    config_dir.mkdir(parents=True)
    server_script.write_text(_STDIO_SERVER)
    servers = {
        _WORKING_SERVER: {
            "type": "stdio",
            "command": runner_executable(),
            "args": [str(server_script)],
        },
        _BROKEN_SERVER: {
            "type": "stdio",
            "command": runner_executable(),
            "args": ["-c", "raise SystemExit(1)"],
        },
    }
    config_path = config_dir / ".claude.json"
    config_path.write_text(json.dumps({"mcpServers": servers}))
    return config_path


def _disabled_servers(config_path: Path, workspace: Path) -> list[str]:
    """Claude Code's saved disabled list for the session's project folder."""
    projects = json.loads(config_path.read_text()).get("projects", {})
    return list(projects.get(str(workspace.resolve()), {}).get("disabledMcpServers", []))


@dataclass(frozen=True)
class _Session:
    base_url: str
    host_id: str
    session_id: str
    claude_config: Path
    workspace: Path


@contextlib.contextmanager
def _claude_native_session_with_servers(
    live_server: str, mock_llm_server_url: str, tmp_path: Path
) -> Iterator[_Session]:
    """Start a host and a claude-native session whose pane is running Claude Code."""
    if shutil.which("claude") is None or shutil.which("tmux") is None:
        pytest.skip("needs the claude CLI and tmux")
    config_dir = tmp_path / "claude-config"
    config_path = _seed_claude_config(config_dir, tmp_path / "docs_server.py")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host_env = {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    with (
        httpx.Client(base_url=live_server, timeout=30) as client,
        isolated_host(
            tmp_path / "host",
            live_server,
            env=host_env,
            command=_host_command(live_server, mock_llm_server_url),
        ) as host,
    ):
        host.wait_online(client, timeout=120, poll_interval=0.5)
        created = create_native_session(
            client,
            live_server,
            harness="claude",
            metadata={"host_id": host.host_id, "workspace": str(workspace)},
        )
        session_id = str(created["session_id"])
        try:
            # The controls only act on a running pane, so wait for Claude Code to start.
            poll_until(
                lambda: (
                    client.get(f"/v1/sessions/{session_id}/live-mcp-servers").json().get("live")
                ),
                timeout_s=180,
                interval_s=1,
            )
            yield _Session(live_server, host.host_id, session_id, config_path, workspace)
        finally:
            client.delete(f"/v1/sessions/{session_id}")


def _open_mcp_panel(request: pytest.FixtureRequest, session: _Session) -> Page:
    """Open the session's chat after setup, so the clip starts at the user's first step."""
    page = request.getfixturevalue("page")
    reviewed_key = json.dumps(f"omnigent:imports-reviewed:{session.host_id}")
    page.add_init_script(f"localStorage.setItem({reviewed_key}, 'true')")
    page.goto(f"{session.base_url}/c/{session.session_id}")
    composer = page.get_by_label("Message the agent")
    if not composer.is_visible():
        page.get_by_test_id("view-mode-chat").click()
    expect(composer).to_be_visible(timeout=60_000)
    composer.fill("/mcp")
    panel = page.get_by_test_id("mcp-server-menu")
    expect(panel.get_by_test_id(f"mcp-live-status-{_WORKING_SERVER}")).to_contain_text(
        "In this session: Enabled", timeout=30_000
    )
    return page


@pytest.mark.timeout(600)
def test_claude_native_mcp_panel_disables_and_enables_a_server(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path: Path,
) -> None:
    with _claude_native_session_with_servers(
        live_server, mock_llm_server_url, tmp_path
    ) as session:
        page = _open_mcp_panel(request, session)
        panel = page.get_by_test_id("mcp-server-menu")
        status = panel.get_by_test_id(f"mcp-live-status-{_WORKING_SERVER}")
        toggle = panel.get_by_test_id(f"mcp-toggle-{_WORKING_SERVER}")
        expect(panel).to_contain_text("saved for this project folder")
        expect(toggle).to_have_text("Disable")
        page.wait_for_timeout(_HOLD_MS)

        toggle.click()
        expect(status).to_have_text("In this session: Disabled", timeout=30_000)
        expect(toggle).to_have_text("Enable")
        assert _disabled_servers(session.claude_config, session.workspace) == [_WORKING_SERVER]
        page.wait_for_timeout(_HOLD_MS)

        toggle.click()
        expect(status).to_have_text("In this session: Enabled", timeout=30_000)
        expect(toggle).to_have_text("Disable")
        assert _disabled_servers(session.claude_config, session.workspace) == []
        page.wait_for_timeout(_HOLD_MS)


@pytest.mark.timeout(600)
def test_claude_native_mcp_panel_reconnects_a_server(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path: Path,
) -> None:
    with _claude_native_session_with_servers(
        live_server, mock_llm_server_url, tmp_path
    ) as session:
        page = _open_mcp_panel(request, session)
        panel = page.get_by_test_id("mcp-server-menu")
        page.wait_for_timeout(_HOLD_MS)

        working = panel.get_by_test_id(f"mcp-server-row-{_WORKING_SERVER}")
        working.get_by_role("button", name="Reconnect").click()
        expect(working.get_by_role("button", name="Reconnecting…")).to_be_visible()
        expect(working.get_by_role("button", name="Reconnect")).to_be_enabled(timeout=60_000)
        expect(working.get_by_role("alert")).to_have_count(0)
        page.wait_for_timeout(_HOLD_MS)

        broken = panel.get_by_test_id(f"mcp-server-row-{_BROKEN_SERVER}")
        broken.get_by_role("button", name="Reconnect").click()
        expect(broken.get_by_role("alert")).to_contain_text(
            f"Reconnect failed: Failed to reconnect to {_BROKEN_SERVER}", timeout=60_000
        )
        page.wait_for_timeout(_HOLD_MS * 2)
