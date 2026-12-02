"""Browser-only contract for Tab and Shift+Tab on composer list items."""

from playwright.sync_api import Page, expect

from tests.browser_ui.chat.session_contract import ChatSessionContract


def test_tab_indents_list_items_and_otherwise_moves_focus(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    """Tab nests a list item and Shift+Tab outdents it; elsewhere Tab still moves focus.

    Only a real browser moves focus on an unhandled Tab, so a component test can't
    show that the composer leaves the key alone off a list item.
    """
    chat = chat_session_contract
    page.goto(chat.url)
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible()
    composer.press_sequentially("- first")
    expect(composer).to_have_value("  - first")
    composer.press("Tab")
    expect(composer).to_have_value("  - first")
    expect(composer).not_to_be_focused()

    composer.focus()
    composer.press("End")
    composer.press("Shift+Enter")
    composer.press_sequentially("second")
    composer.press("Tab")
    expect(composer).to_have_value("  - first\n    - second")
    expect(composer).to_be_focused()
    composer.press("Shift+Enter")
    composer.press_sequentially("third")
    expect(composer).to_have_value("  - first\n    - second\n    - third")
    composer.press("Shift+Tab")
    expect(composer).to_have_value("  - first\n    - second\n  - third")
    expect(composer).to_be_focused()

    # Outdenting an item moves its child too, as one native undo step.
    composer.press("Tab")
    composer.press("Tab")
    deep = "  - first\n    - second\n      - third"
    expect(composer).to_have_value(deep)
    composer.press("ArrowUp")
    composer.press("Shift+Tab")
    moved = "  - first\n  - second\n    - third"
    expect(composer).to_have_value(moved)
    composer.press("Control+z")
    expect(composer).to_have_value(deep)
    composer.press("Control+Shift+z")
    expect(composer).to_have_value(moved)

    composer.press("Enter")
    expect(composer).to_have_value("")
    assert len(chat.event_posts) == 1
    event = chat.event_posts[0]["body"]
    assert event["data"]["content"] == [{"type": "input_text", "text": moved}]
