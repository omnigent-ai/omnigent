"""A nested Claude session receives a follow-up while its background shell runs."""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm, native_claude_mock_session_context
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view, _send
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _open_terminal_view,
    _type_into_tui,
    _wait_terminal_connected,
)
from tests.e2e_ui.sessions._sidebar_helpers import patch_session


@pytest.fixture
def sidebar_claude_session(
    request: pytest.FixtureRequest,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    claude_managed_settings: None,
) -> Iterator[tuple[str, str]]:
    """Use scripted inference by default, with an explicit live lane for managed Claude."""
    if os.environ.get("OMNIGENT_E2E_LIVE_CLAUDE") == "1":
        yield request.getfixturevalue("native_claude_session")
        return
    with native_claude_mock_session_context(
        live_server,
        mock_llm_server_url,
        tmp_path_factory,
        terminal_launch_args=["--allowedTools", "Bash"],
    ) as session:
        yield session


@pytest.mark.timeout(300)
def test_foreground_turn_with_background_shell(
    page: Page,
    sidebar_claude_session: tuple[str, str],
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
    tmp_path: Path,
) -> None:
    """An observing window shows a spinner as soon as the chat reports a turn."""
    base_url, session_id = sidebar_claude_session
    project = (
        httpx.post(f"{base_url}/v1/projects", json={"name": session_id}).raise_for_status().json()
    )
    gate = tmp_path / "release"
    started = tmp_path / "started"
    wait = f"while [ ! -e {shlex.quote(str(gate))} ]; do sleep 1; done"
    commands = [
        ("background", wait, True),
        ("foreground-follow-up", f"touch {shlex.quote(str(started))} && {wait}", False),
    ]
    prompts = []
    for label, command, background in commands:
        marker = f"{label}-{session_id}"
        arguments = {"command": command, "run_in_background": background, "description": label}
        configure_mock_llm(
            mock_llm_server_url,
            [
                {"tool_calls": [{"name": "Bash", "arguments": json.dumps(arguments)}]},
                {"text": "Done."},
            ],
            match=marker,
            required_tools=["Bash"],
        )
        prompts.append(
            f"{marker}: Use Bash with these arguments, then reply Done: {json.dumps(arguments)}"
        )
    try:
        patch_session(base_url, seeded_session[1], project_id=project["id"])
        patch_session(base_url, session_id, nest_source_id=seeded_session[1])
        expanded = json.dumps([session_id])
        page.add_init_script(
            f"localStorage.setItem('omnigent:expanded-project-sections', '{expanded}')"
        )
        url = f"{base_url}/c/{session_id}"
        page.goto(url)
        _ensure_chat_view(page)
        row = page.locator(f'li[data-sidebar-session-id="{session_id}"]')
        badge = row.get_by_test_id("session-state-badge")
        _send(page, prompts[0])
        expect(badge).to_have_attribute("aria-label", "Working in the background", timeout=90_000)
        sender = page.context.new_page()
        sender.goto(url)
        _open_terminal_view(sender)
        _wait_terminal_connected(sender)
        page.bring_to_front()
        # A retrying assertion alone would miss the incorrect frames before the list catches up.
        page.evaluate(
            """id => {
            window.sidebarMismatch = false;
            const check = () => {
                const row = document.querySelector('li[data-sidebar-session-id="' + id + '"]');
                if (document.querySelector('[data-testid="working-indicator"]') &&
                    document.querySelector('button[aria-label="Interrupt"]') &&
                    row?.querySelector('[aria-label="Working in the background"]'))
                    window.sidebarMismatch = true;
            };
            const changes = {subtree: true, childList: true, attributes: true};
            new MutationObserver(check).observe(document.body, changes);
        }""",
            session_id,
        )
        _type_into_tui(sender, prompts[1])
        poll_until(started.exists, timeout_s=90, interval_s=0.2)
        expect(page.get_by_test_id("working-indicator")).to_be_visible()
        expect(badge.get_by_test_id("running-dot")).to_be_visible()
        assert not page.evaluate("window.sidebarMismatch"), (
            "Background icon during foreground turn"
        )
    finally:
        gate.touch()
        httpx.delete(f"{base_url}/v1/projects/{project['id']}").raise_for_status()
