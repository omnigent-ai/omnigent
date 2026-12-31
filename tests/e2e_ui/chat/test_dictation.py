"""e2e: server-side dictation streams transcripts into the composer.

Drives the full loop the unit tests can't: mic capture (Chromium's fake
media device) → AudioWorklet 16 kHz PCM frames → ``WS /v1/dictation/stream``
→ the server's fake engine (``OMNIGENT_DICTATION_ENGINE=fake``, set by the
``live_server`` fixture) → transcript events → live text in the composer
textarea. The fake engine reveals one word of its script per 100 ms of
audio received, so a second of fake-mic streaming produces the full
sentence, finalized by the engine, without any ASR model.

The tests exercise missing Web Speech support and a denied browser speech
service with microphone access still granted. Audio capture and the server
transport stay real; only the speech recognition service is replaced.

A failure here means one of:

- ``/v1/info`` stopped advertising ``dictation_available`` (capability
  plumbing in ``omnigent/server/app.py`` or ``web/src/lib/capabilities.ts``).
- The WebSocket route broke (``omnigent/server/routes/dictation.py``).
- The capture pipeline broke (``web/src/lib/dictation.ts`` worklet/socket).
- The composer stopped applying interim/final updates, or stopped inserting
  them at the caret (``ComposerMicButton.tsx`` / ``useDictationInsert.ts`` /
  ``ChatPage.tsx``).
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from omnigent.server.dictation import FAKE_SCRIPT as _FAKE_SCRIPT

# The capability probe caches per page load; the worklet chunks audio at
# 100 ms; CI machines are slow — a generous ceiling keeps this deflaked.
_TRANSCRIPT_TIMEOUT_MS = 20_000


def _open_server_dictation_page(
    browser: Browser,
    browser_context_args: dict[str, Any],
    base_url: str,
    session_id: str,
) -> tuple[BrowserContext, Page]:
    """Open a chat page pinned to *server* dictation mode.

    Returns ``(context, page)``; the caller owns closing the context. A
    fresh context is built per test to grant the microphone permission,
    and the SpeechRecognition constructors are stripped before boot so the
    button takes the server path deterministically instead of relying on
    Chromium's runtime "network" failure timing.
    """
    # Spread the plugin's context args so --video/--tracing keep working
    # even though each test builds its own context for the mic permission.
    context = browser.new_context(**browser_context_args, permissions=["microphone"])
    page = context.new_page()
    page.add_init_script(
        "Object.defineProperty(window, 'SpeechRecognition',"
        " { value: undefined, configurable: true });"
        "Object.defineProperty(window, 'webkitSpeechRecognition',"
        " { value: undefined, configurable: true });"
    )
    page.goto(f"{base_url}/c/{session_id}")
    return context, page


def test_dictation_streams_transcript_into_composer(
    browser: Browser,
    browser_context_args: dict[str, Any],
    seeded_session: tuple[str, str],
) -> None:
    """Click the mic, speak (fake device), watch the transcript form."""
    base_url, session_id = seeded_session
    context, page = _open_server_dictation_page(
        browser, browser_context_args, base_url, session_id
    )
    try:
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_visible()

        # The button only renders once /v1/info reports dictation_available,
        # so its visibility already asserts the capability plumbing.
        mic = page.get_by_role("button", name="Voice dictation")
        expect(mic).to_be_visible()

        mic.click()
        expect(mic).to_have_attribute("aria-pressed", "true")

        # The fake engine finalizes its script after ~0.5 s of audio; the
        # finalized sentence must land in the composer verbatim.
        expect(composer).to_have_value(
            re.compile(re.escape(_FAKE_SCRIPT)),
            timeout=_TRANSCRIPT_TIMEOUT_MS,
        )

        # A second click finishes the take and sends it once. The composer
        # clears and the dictated sentence is the user message.
        mic.click()
        expect(mic).to_have_attribute("aria-pressed", "false")
        expect(composer).to_have_value("")
        messages = page.get_by_test_id("user-message-content").filter(has_text=_FAKE_SCRIPT)
        expect(messages).to_have_count(1)
        expect(messages).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("surface", ["session", "landing", "side-chat"])
def test_speech_service_denial_falls_back_to_client_audio(
    page: Page,
    seeded_session: tuple[str, str],
    surface: str,
) -> None:
    """A denied speech service can still transcribe the browser's microphone."""
    base_url, session_id = seeded_session
    page.context.grant_permissions(["microphone"])
    page.add_init_script(
        """window.speechRecognitionStarts = 0;
        class UnavailableSpeechRecognition extends EventTarget {
            start() {
                window.speechRecognitionStarts += 1;
                this.dispatchEvent(Object.assign(new Event("error"), {
                    error: "service-not-allowed",
                }));
                this.dispatchEvent(new Event("end"));
            }
            stop() { this.dispatchEvent(new Event("end")); }
        }
        window.SpeechRecognition = UnavailableSpeechRecognition;
        window.webkitSpeechRecognition = UnavailableSpeechRecognition;
        """
    )
    with page.expect_response("**/v1/info") as server_info:
        page.goto(f"{base_url}/" if surface == "landing" else f"{base_url}/c/{session_id}")
    assert server_info.value.json()["dictation_available"] is True
    composer = page.get_by_placeholder(
        "Describe a task to start a new session…" if surface == "landing" else "Send a message…"
    )
    expect(composer).to_be_visible()
    mic = page.get_by_role("button", name="Voice dictation")
    if surface == "side-chat":
        page.get_by_test_id("composer-attach").click()
        page.get_by_role("menuitem", name="Start a new side chat").click()
        composer = page.get_by_placeholder("Ask a side question...")
        mic = page.get_by_role("complementary", name="Workspace").get_by_role(
            "button", name="Voice dictation"
        )
    expect(mic).to_have_attribute("data-server-dictation-available", "true")
    mic.click()

    assert page.evaluate("window.speechRecognitionStarts") == 1
    expect(composer).to_have_value(_FAKE_SCRIPT, timeout=_TRANSCRIPT_TIMEOUT_MS)
    expect(mic).to_have_attribute("aria-pressed", "true")
    # Cancel the fallback take without creating a session or side chat.
    page.keyboard.press("Escape")
    expect(mic).to_have_attribute("aria-pressed", "false")
    expect(composer).to_have_value("")


def test_hotkey_toggles_dictation(
    browser: Browser,
    browser_context_args: dict[str, Any],
    seeded_session: tuple[str, str],
) -> None:
    """⌘⌥V (Ctrl+Alt+V on CI's Linux) starts and stops dictation.

    The chord is matched on the physical ``KeyV`` code, so this exercises
    the same window keydown path a real keyboard drives — not the mic
    button's onClick. Mirrors the Ctrl+Alt chord coverage in
    ``tests/e2e_ui/hotkeys/test_sidebar_hotkeys.py``.
    """
    base_url, session_id = seeded_session
    context, page = _open_server_dictation_page(
        browser, browser_context_args, base_url, session_id
    )
    try:
        expect(page.get_by_placeholder("Send a message…")).to_be_visible()
        mic = page.get_by_role("button", name="Voice dictation")
        expect(mic).to_be_visible()
        expect(mic).to_have_attribute("aria-pressed", "false")

        # Start via the hotkey — server handshake flips aria-pressed once
        # audio flows.
        page.keyboard.press("ControlOrMeta+Alt+KeyV")
        expect(mic).to_have_attribute("aria-pressed", "true", timeout=_TRANSCRIPT_TIMEOUT_MS)
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_have_value(
            re.compile(re.escape(_FAKE_SCRIPT)),
            timeout=_TRANSCRIPT_TIMEOUT_MS,
        )

        # The chord ends the take and keeps the text. It does not send;
        # the mic button and Enter do that.
        page.keyboard.press("ControlOrMeta+Alt+KeyV")
        expect(mic).to_have_attribute("aria-pressed", "false")
        expect(composer).to_have_value(re.compile(re.escape(_FAKE_SCRIPT)))
    finally:
        context.close()


def test_enter_while_listening_sends_text(
    browser: Browser,
    browser_context_args: dict[str, Any],
    seeded_session: tuple[str, str],
) -> None:
    """Enter ends dictation, sends the dictated text once, and clears the composer."""
    base_url, session_id = seeded_session
    context, page = _open_server_dictation_page(
        browser, browser_context_args, base_url, session_id
    )
    try:
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_visible()
        # Normalize the starting draft so the assertions are exact.
        composer.fill("")

        mic = page.get_by_role("button", name="Voice dictation")
        mic.click()
        expect(mic).to_have_attribute("aria-pressed", "true")
        expect(composer).to_have_value(
            re.compile(re.escape(_FAKE_SCRIPT)),
            timeout=_TRANSCRIPT_TIMEOUT_MS,
        )

        # A focused button would normally turn modified Enter into a click.
        for count, chord in enumerate(("Shift+Enter", "Alt+Enter"), start=1):
            mic.focus()
            page.keyboard.press(chord)
            expect(composer).to_be_focused()
            expect(composer).to_have_value(_FAKE_SCRIPT + "\n" * count)
            expect(mic).to_have_attribute("aria-pressed", "true")

        # Enter flushes the take and sends once. The capture-phase handler
        # owns the key, so the composer does not also submit it.
        page.keyboard.press("Enter")
        expect(mic).to_have_attribute("aria-pressed", "false")
        expect(composer).to_have_value("")
        messages = page.get_by_test_id("user-message-content").filter(has_text=_FAKE_SCRIPT)
        expect(messages).to_have_count(1)
        expect(messages).to_be_visible()
    finally:
        context.close()


def test_transcript_lands_at_the_caret(
    browser: Browser,
    browser_context_args: dict[str, Any],
    seeded_session: tuple[str, str],
) -> None:
    """Dictation inserts at the caret, not at the end of the draft.

    The reported flow: paste a block of context, click above it, dictate the
    instructions that should lead. Drives the real caret through the browser
    (click + Ctrl+Home) rather than calling the hook, so it also covers the
    composer's ``onFocus`` wiring and the caret surviving the mic button
    taking focus on click.
    """
    base_url, session_id = seeded_session
    context, page = _open_server_dictation_page(
        browser, browser_context_args, base_url, session_id
    )
    try:
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_visible()

        # Paste a block of context, then put the caret at the very top.
        composer.fill("PASTED CONTEXT")
        composer.click()
        composer.evaluate("input => input.setSelectionRange(0, 0)")

        mic = page.get_by_role("button", name="Voice dictation")
        mic.click()
        expect(mic).to_have_attribute("aria-pressed", "true")
        expect(composer).to_have_value(
            re.compile(re.escape(_FAKE_SCRIPT)),
            timeout=_TRANSCRIPT_TIMEOUT_MS,
        )

        # While the take is live the dictated words lead the pasted block.
        # A second click would send; Escape discards back to the snapshot,
        # which is what this test needs in order to dictate again.
        expect(composer).to_have_value(f"{_FAKE_SCRIPT} PASTED CONTEXT")
        page.keyboard.press("Escape")
        expect(mic).to_have_attribute("aria-pressed", "false")
        expect(composer).to_have_value("PASTED CONTEXT")

        # The second take must honor the caret at the start again.
        composer.click()
        composer.evaluate("input => input.setSelectionRange(0, 0)")
        mic.click()
        expect(mic).to_have_attribute("aria-pressed", "true")
        expect(composer).to_have_value(
            f"{_FAKE_SCRIPT} PASTED CONTEXT",
            timeout=_TRANSCRIPT_TIMEOUT_MS,
        )
        page.keyboard.press("Escape")
        expect(mic).to_have_attribute("aria-pressed", "false")
        expect(composer).to_have_value("PASTED CONTEXT")
    finally:
        context.close()


def test_escape_while_listening_discards_text(
    browser: Browser,
    browser_context_args: dict[str, Any],
    seeded_session: tuple[str, str],
) -> None:
    """Esc ends dictation and reverts the composer to its pre-dictation text."""
    base_url, session_id = seeded_session
    context, page = _open_server_dictation_page(
        browser, browser_context_args, base_url, session_id
    )
    try:
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_visible()
        # Empty snapshot at voice start, so a correct discard empties it again.
        composer.fill("")

        mic = page.get_by_role("button", name="Voice dictation")
        mic.click()
        expect(mic).to_have_attribute("aria-pressed", "true")
        expect(composer).to_have_value(
            re.compile(re.escape(_FAKE_SCRIPT)),
            timeout=_TRANSCRIPT_TIMEOUT_MS,
        )

        # Esc discards: dictation ends and the dictated text is dropped,
        # reverting to the empty pre-dictation snapshot.
        page.keyboard.press("Escape")
        expect(mic).to_have_attribute("aria-pressed", "false")
        expect(composer).to_have_value("")
    finally:
        context.close()
