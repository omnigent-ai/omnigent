"""E2E: Chat view moves a running Claude Code shell command to the background.

The real ``claude`` CLI runs in the session terminal with the mock LLM scripting
a foreground ``Bash`` call that would block the turn. From the chat view the user
either presses Ctrl+B in the composer or picks Run in background from the
QuickPick ⌘K palette. The runner presses Ctrl+B in Claude Code's TUI, the command
keeps running as a background task, and the turn finishes while the composer's
tally counts the task.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui._quick_pick_palette import enable_quick_pick_palette, run_palette_command
from tests.e2e_ui.chat.test_turn_setup_credential_failure import hold_for_recording
from tests.e2e_ui.conftest import configure_mock_llm, native_claude_mock_session_context
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view, _send
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _open_terminal_view,
    _pane_text,
    _wait_terminal_connected,
)

pytestmark = pytest.mark.skipif(
    bool(os.environ.get("LLM_API_KEY")),
    reason="requires the mock LLM lane: the turn scripts an exact Bash call",
)

_TURN_TIMEOUT_MS = 150_000


@pytest.fixture
def bash_claude_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    claude_managed_settings: None,
) -> Iterator[tuple[str, str]]:
    """A claude-native session whose Claude Code may run Bash unasked."""
    with native_claude_mock_session_context(
        live_server,
        mock_llm_server_url,
        tmp_path_factory,
        terminal_launch_args=["--allowedTools", "Bash"],
    ) as session:
        yield session


def _press_ctrl_b(page: Page) -> None:
    page.get_by_placeholder("Send a message…").click()
    page.keyboard.press("Control+b")


@pytest.mark.nightly
@pytest.mark.timeout(400)
@pytest.mark.parametrize("trigger", ["ctrl_b", "palette"])
def test_running_command_moves_to_background_from_chat(
    request: pytest.FixtureRequest,
    bash_claude_session: tuple[str, str],
    mock_llm_server_url: str,
    tmp_path: Path,
    trigger: str,
) -> None:
    base_url, session_id = bash_claude_session
    started = tmp_path / "started"
    marker = f"background-{trigger}-{session_id}"
    arguments = {
        "command": f"touch {shlex.quote(str(started))} && sleep 120",
        "description": "Long build",
    }
    configure_mock_llm(
        mock_llm_server_url,
        [
            {"tool_calls": [{"name": "Bash", "arguments": json.dumps(arguments)}]},
            {"text": "Done. The build keeps running in the background."},
        ],
        match=marker,
        required_tools=["Bash"],
    )

    page: Page = request.getfixturevalue("page")
    if trigger == "palette":
        # The session's own ⌘K commands are listed by the QuickPick palette.
        enable_quick_pick_palette(page)
    page.goto(f"{base_url}/c/{session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _ensure_chat_view(page)
    _send(page, f"{marker}: run the long build")

    # The foreground command holds the turn open.
    poll_until(started.exists, timeout_s=_TURN_TIMEOUT_MS / 1000)
    interrupt = page.get_by_role("button", name="Interrupt")
    expect(interrupt).to_be_visible(timeout=30_000)
    # Claude Code takes its background key once it offers it under the running command.
    poll_until(
        lambda: "to run in background" in _pane_text(base_url, session_id),
        timeout_s=30,
    )
    hold_for_recording(page, 2_000)

    if trigger == "ctrl_b":
        _press_ctrl_b(page)
    else:
        run_palette_command(page, "Run in background", "Run in background", closes=True)

    # Claude Code detaches the command, the turn ends, and the tally counts the task.
    expect(page.get_by_text("Done. The build keeps running in the background.")).to_be_visible(
        timeout=_TURN_TIMEOUT_MS
    )
    expect(interrupt).to_have_count(0, timeout=30_000)
    pill = page.get_by_test_id("background-task-pill")
    expect(pill).to_have_attribute("aria-label", "1 background task still running", timeout=30_000)
    pill.click()
    expect(page.get_by_test_id("background-task-command").first).to_contain_text("sleep 120")
    hold_for_recording(page, 3_000)
