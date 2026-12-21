"""Reply quotes must interleave with typed answers, not group above the draft.

Journey: quote one passage of an assistant reply with the floating
"Reply" button, type an answer, quote a second passage, type a second
answer, and send. The message must preserve the user's interleaved
order (quote, answer, quote, answer); a composer that keeps quotes in
a separate list above the textarea and prepends them all on send
produces quote, quote, answer, answer instead.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import httpx
from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import configure_mock_llm, fetch_with_retry, seed_committed_turn

_PARA_1 = "The moon has no atmosphere to scatter sunlight."
_PARA_2 = "Lunar surface temperatures swing by hundreds of degrees."
_ANSWER_1 = "Answer to the first passage: that explains the stark shadows."
_ANSWER_2 = "Answer to the second passage: so landings target lunar dawn."


def _quote_passage(page: Page, passage: str) -> None:
    """Select *passage* inside the assistant message and click Reply."""
    target = page.locator('[data-role="assistant"]').get_by_text(passage, exact=True)
    expect(target).to_be_visible()
    target.evaluate(
        """element => {
        const range = document.createRange();
        range.selectNodeContents(element);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        document.dispatchEvent(new Event("selectionchange"));
    }"""
    )
    page.get_by_role("button", name="Reply", exact=False).click()


def test_reply_quotes_interleave_with_typed_answers(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    base_url, session_id = seeded_session
    seed_committed_turn(
        session_id,
        prompt="Tell me two facts about the moon",
        reply=f"{_PARA_1}\n\n{_PARA_2}",
    )
    # The sent draft reaches the mock LLM as one message; ack it so the
    # turn settles instead of erroring after the send this test asserts on.
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "Acknowledged."}],
        key="quote-interleave",
        match=_ANSWER_2,
    )

    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible()

    # Quote passage 1, answer it, then quote passage 2 and answer that too —
    # the user drafts each answer under the passage it answers.
    _quote_passage(page, _PARA_1)
    remove_quote = page.get_by_role("button", name="Remove quote", exact=True)
    expect(remove_quote).to_have_count(1)
    composer.fill(_ANSWER_1)

    _quote_passage(page, _PARA_2)
    expect(remove_quote).to_have_count(2)
    composer.fill(_ANSWER_2)

    events_url = f"{base_url}/v1/sessions/{session_id}/events"
    with page.expect_request(events_url) as sent_request:
        page.get_by_role("button", name="Send", exact=True).click()

    # Let the sent draft render as a user bubble before asserting, so a
    # failing run still shows the user-visible outcome in the transcript.
    sent_bubble = page.locator(
        '[data-testid="message-bubble"][data-role="user"]', has_text=_ANSWER_2
    )
    expect(sent_bubble).to_be_visible(timeout=15_000)

    content = sent_request.value.post_data_json["data"]["content"]
    assert content and content[0]["type"] == "input_text"
    text = content[0]["text"]
    assert text == f"> {_PARA_1}\n\n{_ANSWER_1}\n\n> {_PARA_2}\n\n{_ANSWER_2}"

    positions = {
        "first quote": text.find(f"> {_PARA_1}"),
        "first answer": text.find(_ANSWER_1),
        "second quote": text.find(f"> {_PARA_2}"),
        "second answer": text.find(_ANSWER_2),
    }
    missing = [name for name, pos in positions.items() if pos < 0]
    assert not missing, f"sent message lost segments {missing}: {text!r}"

    ordered = sorted(positions, key=positions.__getitem__)
    assert ordered == ["first quote", "first answer", "second quote", "second answer"], (
        "reply quotes were grouped above the draft instead of interleaved "
        f"with the typed answers — sent order {ordered}: {text!r}"
    )

    # Post-fix the turn completes: the mock LLM acks the interleaved reply.
    expect(
        page.locator(
            '[data-testid="message-bubble"][data-role="assistant"]', has_text="Acknowledged."
        )
    ).to_be_visible(timeout=60_000)


_OTHER_TITLE = "Launch checklist"


def _with_codemirror_composer(page: Page) -> None:
    """Answer ``/v1/info`` with the server's own payload and the CodeMirror composer on."""

    def answer(route: Route) -> None:
        response = fetch_with_retry(route)
        info = response.json()
        info["features"] = {**(info.get("features") or {}), "chat_composer_codemirror": True}
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", answer)


def _paste_image(target: Locator, filename: str) -> None:
    """Paste a small PNG named *filename* into *target*, as the clipboard carries one."""
    target.evaluate(
        """async (target, filename) => {
            const canvas = document.createElement("canvas");
            canvas.width = 80;
            canvas.height = 60;
            canvas.getContext("2d").fillRect(0, 0, 80, 60);
            const png = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
            const transfer = new DataTransfer();
            transfer.items.add(new File([png], filename, { type: "image/png" }));
            target.dispatchEvent(new ClipboardEvent("paste", {
                clipboardData: transfer, bubbles: true, cancelable: true,
            }));
        }""",
        filename,
    )


def _capture_both_schemes(page: Page, name: str) -> None:
    """Save the composer as ``name``-light/-dark.png under OMNIGENT_E2E_CAPTURES, when it's set."""
    target = os.environ.get("OMNIGENT_E2E_CAPTURES")
    if not target:
        return
    form = page.get_by_label("Message the agent").locator("xpath=ancestor::form")
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        form.screenshot(path=str(Path(target, f"{name}-{scheme}.png")))
    page.emulate_media(color_scheme="light")


def test_a_reply_draft_shows_a_tagged_session_and_a_pasted_image_as_chips(
    page: Page, seeded_session_pair: tuple[str, str, str]
) -> None:
    """With the CodeMirror composer, a session tagged with @ and an image pasted after a Reply
    show as chips beside the quote card, as they do in a draft without one."""
    base_url, session_id, other_id = seeded_session_pair
    httpx.patch(
        f"{base_url}/v1/sessions/{other_id}", json={"title": _OTHER_TITLE}, timeout=10.0
    ).raise_for_status()
    seed_committed_turn(session_id, prompt="Tell me a fact about the moon", reply=_PARA_1)

    _with_codemirror_composer(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_label("Message the agent")
    expect(composer).to_have_class(re.compile(r"\bcm-content\b"), timeout=30_000)

    _quote_passage(page, _PARA_1)
    expect(page.get_by_test_id("composer-reply-quote")).to_have_count(1)
    composer.press("End")
    composer.press_sequentially("Compare with @Launch")
    page.get_by_title(f"Tag session {_OTHER_TITLE}").click()
    _paste_image(composer, "shot.png")

    # Both tags reach the draft's text; captured before the chips are checked, so a run
    # without them still shows the draft.
    expect(composer).to_contain_text(f"@{_OTHER_TITLE}")
    expect(composer).to_contain_text("@shot.png")
    _capture_both_schemes(page, "reply-draft-chips")
    chips = composer.get_by_test_id("composer-mention-token")
    expect(chips).to_have_text([f"@{_OTHER_TITLE}", "@shot.png"], timeout=10_000)
