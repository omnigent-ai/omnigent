"""Tasks a Claude parent sends its helper read as sent by the parent, not typed by the user."""

import json
import re
import uuid

import httpx
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import (
    configure_mock_llm,
    native_claude_mock_session_context,
    open_right_rail,
)

from .test_message_render_parity import _ASSISTANT, _USER

_TURN_TIMEOUT_MS = 180_000


def _send(page: Page, text: str, reply: str, *, approve: bool = False) -> None:
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_enabled(timeout=_TURN_TIMEOUT_MS)
    composer.fill(text)
    composer.press("Enter")
    if approve:
        card = page.locator('[data-testid="approval-card"][data-state="pending"]')
        card.get_by_role("button", name="Approve", exact=True).click(timeout=_TURN_TIMEOUT_MS)
    expect(page.locator(_ASSISTANT).filter(has_text=reply)).to_be_visible(timeout=_TURN_TIMEOUT_MS)


def _script(mock_url: str, match: str, tool: str, arguments: dict[str, str], reply: str) -> None:
    call = {
        "call_id": f"toolu_{uuid.uuid4().hex[:12]}",
        "name": tool,
        "arguments": json.dumps(arguments),
    }
    configure_mock_llm(
        mock_url, [{"tool_calls": [call]}, {"text": reply}], match=match, required_tools=["Bash"]
    )


def test_claude_helper_tasks_show_their_sender(
    request,
    live_server: str,
    mock_llm_server_url: str,
    tmp_path_factory,
    claude_managed_settings: None,
) -> None:
    nonce = uuid.uuid4().hex[:8]
    task = f"List three warm colors (color-task-{nonce})."
    follow_up = f"Now add one cool color (color-follow-up-task-{nonce})."
    note = f"Thanks, that is all for now (my-own-note-for-the-helper-{nonce})."
    for token, reply in (
        (f"color-task-{nonce}", f"warm-{nonce}"),
        (f"color-follow-up-task-{nonce}", f"cool-{nonce}"),
        (f"my-own-note-for-the-helper-{nonce}", f"noted-{nonce}"),
    ):
        configure_mock_llm(
            mock_llm_server_url, [{"text": reply}], match=token, required_tools=["Bash"]
        )

    with native_claude_mock_session_context(
        live_server, mock_llm_server_url, tmp_path_factory
    ) as (base_url, parent):
        agent_id = httpx.get(f"{base_url}/v1/sessions/{parent}", timeout=15).json()["agent_id"]
        create = {"agent_id": agent_id, "title": "Color helper", "message": task}
        _script(
            mock_llm_server_url,
            f"start-helper-{nonce}",
            "mcp__omnigent__sys_session_create",
            create,
            f"started-{nonce}",
        )
        page: Page = request.getfixturevalue("page")
        page.goto(f"{base_url}/c/{parent}")
        _send(
            page,
            f"Start a helper session and give it a color task (start-helper-{nonce}).",
            f"started-{nonce}",
            approve=True,
        )
        open_right_rail(page)
        rail = page.get_by_role("complementary", name="Workspace")
        rail.get_by_role("tab", name=re.compile("^Agents")).click()
        helper_row = rail.get_by_test_id("subagent-row")
        expect(helper_row).to_have_count(1, timeout=60_000)
        helper = helper_row.get_attribute("data-child-session-id")
        _script(
            mock_llm_server_url,
            f"send-helper-follow-up-{nonce}",
            "mcp__omnigent__sys_session_send",
            {"session_id": helper, "args": follow_up},
            f"sent-{nonce}",
        )
        _send(
            page,
            f"Send the helper a follow-up color task (send-helper-follow-up-{nonce}).",
            f"sent-{nonce}",
            approve=True,
        )

        helper_row.click()
        page.wait_for_url(re.compile(rf"/c/{helper}$"))
        expect(page.locator(_ASSISTANT).filter(has_text=f"cool-{nonce}")).to_be_visible(
            timeout=_TURN_TIMEOUT_MS
        )
        _send(page, note, f"noted-{nonce}")
        for reload_history in (False, True):
            if reload_history:
                page.reload()
            messages = page.locator(_USER)
            expect(messages).to_have_count(3, timeout=60_000)
            for sent_by_claude in (task, follow_up):
                origin = messages.filter(has_text=sent_by_claude).get_by_test_id("message-origin")
                expect(origin).to_be_visible(timeout=30_000)
            expect(messages.filter(has_text=note).get_by_test_id("message-origin")).to_have_count(
                0
            )
