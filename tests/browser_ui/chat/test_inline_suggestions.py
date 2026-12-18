"""Next prompts in an idle session opened from the sidebar."""

import time

import pytest
from playwright.sync_api import Page, Request, expect

from tests.browser_ui.chat.session_contract import ChatSessionContract, message_item


@pytest.mark.parametrize(
    ("harness", "age", "background"),
    [("codex-native", 0, False), ("codex-native", 3 * 3600, False), ("claude-native", 0, True)],
)
def test_suggest_when_returning_to_chat(
    page: Page,
    chat_session_contract: ChatSessionContract,
    harness: str,
    age: int,
    background: bool,
) -> None:
    chat = chat_session_contract
    chat.harness = harness
    chat.features["prompt_suggestions"] = True
    chat.update_session(permission_level=4)
    reply = message_item("answer", "assistant", "Shall I show the tests?", response_id="r1")
    reply["created_at"] = int(time.time()) - age
    chat.set_items(
        [
            reply,
            message_item("question", "user", "Show the function first", response_id="r1"),
        ]
    )
    requests: list[object] = []

    def suggest(request: Request) -> dict[str, str]:
        requests.append(request.post_data_json)
        return {"text": "Show the tests"}

    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/ui/prompt-suggestion", suggest, method="POST"
    )
    if background:
        page.clock.install()
        page.add_init_script(
            "Object.defineProperty(document, 'hidden', {value:true, configurable:true})"
        )
    page.goto(chat.url)
    expect(page.get_by_text("Shall I show the tests?", exact=True)).to_be_visible()
    box = page.get_by_label("Message the agent", exact=True)
    if background:
        # Advance past the debounce while the window is still hidden.
        page.clock.run_for(1500)
        assert not requests
        page.evaluate(
            "delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))"
        )
    expect(box).to_have_attribute("placeholder", "Show the tests", timeout=3500)
    expect(page.get_by_label("Dismiss suggestion")).to_be_visible()
    box.press("Tab")
    expect(box).to_have_value("Show the tests")
    assert requests == [{"reply_id": "answer"}]
    assert not chat.event_posts
