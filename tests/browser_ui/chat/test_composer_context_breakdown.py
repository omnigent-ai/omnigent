"""The composer's `/context` command opens the Context usage tray."""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.browser_ui.chat.session_contract import ChatSessionContract


def test_slash_context_opens_the_runner_breakdown(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    """`/context` opens the ring's tray with the server's rows and a failed attempt."""
    chat = chat_session_contract
    chat.seed_transcript(2)
    chat.update_session(context_window=200_000, last_total_tokens=48_200)
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/context-breakdown",
        {
            "session_id": chat.session_id,
            "measured": {"total_tokens": 48_200, "context_window": 200_000},
            "categories": [
                {
                    "kind": "tools",
                    "tokens": 11_800,
                    "source": "estimated",
                    "origin": "runner",
                    "count": 27,
                    "detail": "27 tools · MCP: github",
                },
                {"kind": "message", "tokens": 40, "source": "estimated", "origin": "runner"},
                {"kind": "free", "tokens": 151_800, "source": "measured", "origin": "server"},
            ],
            "attachments": [],
            "bytes_per_token": 4,
            "failed_attempt": {
                "total_tokens": 191_200,
                "categories": [
                    {
                        "kind": "history",
                        "tokens": 191_200,
                        "source": "estimated",
                        "origin": "runner",
                        "detail": "212 messages and tool calls",
                    }
                ],
            },
        },
    )
    page.goto(chat.url)
    chat.wait_for_stream()
    expect(page.get_by_test_id("composer-context-ring")).to_be_visible()

    composer = page.get_by_role("textbox").first
    composer.fill("/context")
    composer.press("Enter")

    tray = page.get_by_role("region", name="Context usage")
    expect(tray).to_be_visible()
    # The command clears itself instead of sending a message.
    expect(composer).to_have_value("")
    tools = tray.get_by_test_id("context-row-tools")
    # A runner row with tokens takes a segment of the usage bar.
    expect(tray.get_by_test_id("context-segment-tools")).to_be_visible()
    expect(tools).to_contain_text("~11.8K")
    expect(tools).to_contain_text("27 tools · MCP: github")
    expect(tray.get_by_test_id("context-failed-attempt")).to_contain_text(
        "Last request was too long"
    )
    assert chat.event_posts == []
