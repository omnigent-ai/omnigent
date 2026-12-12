"""Browser-only contract for Tab and Shift+Tab on composer list items."""

from playwright.sync_api import Page, Route, expect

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


def test_numbered_steps_with_bullets_keep_their_nesting_when_sent(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    """Typed from the keyboard, a numbered list with bullets under its steps is sent and
    rendered nested, so the agent receives the hierarchy.
    """
    chat = chat_session_contract
    page.goto(chat.url)
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible()
    composer.press_sequentially("1. Prep my 1:1s")
    composer.press("Shift+Enter")
    composer.press("Tab")
    # A bullet typed as the nested item's only text replaces its "1." marker.
    composer.press_sequentially("- Pull last two meetings' notes")
    composer.press("Shift+Enter")
    composer.press_sequentially("Flag open action items")
    composer.press("Shift+Enter")
    # A newline on the empty nested bullet moves it out to the next step.
    composer.press("Shift+Enter")
    composer.press_sequentially("Draft the risk brief")
    composer.press("Shift+Enter")
    composer.press("Tab")
    composer.press_sequentially("- Skip FYI section")
    nested = (
        "  1. Prep my 1:1s\n"
        "     - Pull last two meetings' notes\n"
        "     - Flag open action items\n"
        "  2. Draft the risk brief\n"
        "     - Skip FYI section"
    )
    expect(composer).to_have_value(nested)

    composer.press("Enter")
    expect(composer).to_have_value("")
    assert len(chat.event_posts) == 1
    event = chat.event_posts[0]["body"]
    assert event["data"]["content"] == [{"type": "input_text", "text": nested}]
    steps = page.locator("ol > li").filter(has=page.locator("ul > li"))
    expect(steps).to_have_count(2)
    expect(steps.first.locator("ul > li")).to_have_text(
        ["Pull last two meetings' notes", "Flag open action items"]
    )
    expect(steps.nth(1).locator("ul > li")).to_have_text(["Skip FYI section"])


def test_tab_on_a_selection_moves_every_item_and_renumbers(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    """Tab and Shift+Tab move every selected item and renumber the lists around them."""
    chat = chat_session_contract
    page.goto(chat.url)
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible()
    composer.press_sequentially("1. Book flights")
    for step in ("Reserve hotel", "Rent a car", "Pack"):
        composer.press("Shift+Enter")
        composer.press_sequentially(step)
    flat = "  1. Book flights\n  2. Reserve hotel\n  3. Rent a car\n  4. Pack"
    expect(composer).to_have_value(flat)

    composer.press("ArrowUp")
    composer.press("ArrowUp")
    composer.press("Home")
    composer.press("Shift+ArrowDown")
    composer.press("Shift+End")
    composer.press("Tab")
    expect(composer).to_have_value(
        "  1. Book flights\n     1. Reserve hotel\n     2. Rent a car\n  2. Pack"
    )
    expect(composer).to_be_focused()
    composer.press("Shift+Tab")
    expect(composer).to_have_value(flat)


def test_shift_tab_outdents_a_nested_item_before_stepping_permission_mode(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    """In a Claude-native session, Shift+Tab outdents a nested item and leaves the
    permission mode alone; on a top-level item it still steps the mode.
    """
    chat = chat_session_contract
    labels = {"omnigent.wrapper": "claude-code-native-ui"}
    chat.set_catalog(harness="claude", selected_model="sonnet", models=[{"id": "sonnet"}])
    chat.update_session(labels={**labels, "omnigent.claude_native.permission_mode": "default"})

    def land_permission_change(route: Route) -> None:
        body = route.request.post_data_json if route.request.method == "PATCH" else None
        if isinstance(body, dict) and isinstance(body.get("permission_mode"), str):
            chat.update_session(
                labels={
                    **labels,
                    "omnigent.claude_native.permission_mode": body["permission_mode"],
                }
            )
        route.fallback()

    page.route(f"**/v1/sessions/{chat.session_id}", land_permission_change)
    page.goto(chat.url)
    composer = page.get_by_label("Message the agent")
    chip = page.get_by_test_id("composer-permission-chip")
    expect(chip).to_be_visible()
    starting_mode = chip.inner_text()

    composer.press_sequentially("- Run the tests")
    composer.press("Shift+Enter")
    composer.press("Tab")
    composer.press_sequentially("Fix lint")
    expect(composer).to_have_value("  - Run the tests\n    - Fix lint")
    composer.press("Shift+Tab")
    expect(composer).to_have_value("  - Run the tests\n  - Fix lint")
    expect(chip).to_have_text(starting_mode)
    assert chat.session_patches == []

    composer.press("Shift+Tab")
    expect(chip).not_to_have_text(starting_mode)
    expect(composer).to_have_value("  - Run the tests\n  - Fix lint")
    assert len(chat.session_patches) == 1
    assert chat.session_patches[0]["permission_mode"] != "default"
