"""E2E: accepting all edits on a real Claude directory prompt stops later prompts there.

A Manual-mode Claude Code session writes two files in a directory outside its
workspace. The first Write asks for directory access; choosing "Accept all edits
& allow directories" must let the second Write run without another approval card.
Only the model replies are scripted; Claude Code, its hooks, and the browser run live.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e._native_resume_helpers import wait_for_terminal_ready
from tests.e2e_ui.conftest import (
    configure_mock_llm,
    native_claude_mock_session_context,
    reset_mock_llm,
)

_PENDING_CARD = '[data-testid="approval-card"][data-state="pending"]'
_RESPONDED_CARD = '[data-testid="approval-card"][data-state="responded"]'


@pytest.fixture
def native_claude_manual_session(
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    claude_managed_settings: None,
) -> Iterator[tuple[str, str]]:
    """A real Claude CLI launched into Manual mode against the mock provider."""
    with native_claude_mock_session_context(
        live_server,
        mock_llm_server_url,
        tmp_path_factory,
        terminal_launch_args=["--permission-mode", "default"],
    ) as session:
        yield session


@pytest.mark.nightly
@pytest.mark.timeout(300)
def test_accept_all_edits_on_directory_prompt_stops_later_prompts(
    request: pytest.FixtureRequest,
    native_claude_manual_session: tuple[str, str],
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The second out-of-workspace Write runs without a card once all edits are accepted."""
    base_url, session_id = native_claude_manual_session
    outside = tmp_path_factory.mktemp("outside-workspace")
    first, second = outside / "first.txt", outside / "second.txt"
    marker = uuid.uuid4().hex[:12]
    completion = f"Both files written ({marker})."
    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"toolu_write_{index}_{marker}",
                        "name": "Write",
                        "arguments": json.dumps({"file_path": str(path), "content": f"{index}\n"}),
                    }
                ]
            }
            for index, path in enumerate((first, second), start=1)
        ]
        + [{"text": completion}],
        match=marker,
        required_tools=["Write"],
    )
    with httpx.Client(base_url=base_url, timeout=10) as client:
        wait_for_terminal_ready(client, conversation_id=session_id, harness="claude", timeout=90)

    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_role("textbox", name="Message the agent")
    expect(composer).to_be_visible(timeout=60_000)
    composer.fill(f"Write first.txt and second.txt in {outside} ({marker}).")
    page.get_by_role("button", name="Send", exact=True).click()

    card = page.locator(_PENDING_CARD)
    expect(card).to_have_count(1, timeout=90_000)
    expect(card).to_contain_text(str(first))
    expect(card).to_contain_text(str(outside))
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        # Hold the offered directory and actions on screen before choosing one.
        page.wait_for_timeout(2_000)
    card.get_by_role("button", name="Accept all edits & allow directories").click()

    expect(page.get_by_text(completion)).to_be_visible(timeout=90_000)
    expect(page.locator(_PENDING_CARD)).to_have_count(0)
    responded = page.locator(_RESPONDED_CARD)
    expect(responded).to_have_count(1)
    expect(responded).to_contain_text("Approved · auto-accepting edits")
    expect(responded).to_contain_text("Allowed directories:")
    assert first.read_text() == "1\n"
    assert second.read_text() == "2\n"
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        responded.scroll_into_view_if_needed()
        page.wait_for_timeout(2_000)
