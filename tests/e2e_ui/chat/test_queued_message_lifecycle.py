"""E2E: the optimistic user-message bubble lifecycle in the chat surface.

These browser tests drive the real SPA against a spawned server and
exercise the path a queued/optimistic user message takes:

    send → optimistic bubble renders immediately → server consumes it
    (``session.input.consumed``) → bubble promotes into committed
    history (not dropped, not duplicated) → survives navigation.

They guard the store wiring this change refactored — the
``session.input.consumed`` promotion in ``chatStore.handleSessionEvent``
and the ``bindStream`` snapshot hydration of ``pendingUserMessages``. A
regression in the promote path (dropping the bubble, double-rendering
it, or popping the wrong pending entry) turns these red.

Scope caveat — read before assuming these cover everything:

The ``pending_inputs`` server-side replay this change adds is
**native-terminal only** (claude-native / codex-native): only those
sessions defer persistence to the transcript forwarder and need the
in-memory replay to survive a rebind. The e2e_ui harness runs an
``openai-agents`` agent (``conftest._TEST_AGENT_YAML``) — native claude
needs the ``claude`` CLI binary + tmux, which this harness doesn't
provide. So on this agent the user message persists at POST time and is
re-loaded from ``items`` on navigation; the native ``pending_inputs``
replay itself is covered by the unit tests
(``tests/runtime/test_pending_inputs.py`` and the ``chatStore``
``session.input.consumed`` / ``bindStream`` suites). What these e2e
tests faithfully verify is the **client** lifecycle (optimistic render,
promote-without-drop-or-dup, queue-while-streaming, navigation
hydration) end-to-end through the real SPA.

User-message bubbles are ``data-testid="message-bubble"`` +
``data-role="user"`` (see ``ChatPage.tsx``). The user's own message
text is deterministic regardless of the LLM's reply, so assertions key
off unique sentinel strings — no dependence on model output.
"""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm

# Unique sentinels per test so a user bubble is unambiguously locatable
# and can't collide with the assistant's reply text. Worded so the model
# has no reason to echo them verbatim into its own bubble.
_NAV_MSG = "sentinel-nav-7f3a remember this exact phrase"
_PROMOTE_MSG = "sentinel-promote-91b2 keep this bubble"
_QUEUE_MSG_A = "sentinel-queue-a-4d1e first of two"
_QUEUE_MSG_B = "sentinel-queue-b-8c6f second of two"
_RELOAD_MSG_A = "sentinel-reload-a-2b7c hold this turn open"
_RELOAD_MSG_B = "sentinel-reload-b-6e0d queued behind it"

# Equal-length tokens: the mock routes a request to the rightmost match, so B's
# turn (whose history also carries A) gets B's queue.
_FLUSH_TOKEN_A = "sentinel-flush-a-5c2d"
_FLUSH_TOKEN_B = "sentinel-flush-b-9e4a"
_FLUSH_MSG_A = f"{_FLUSH_TOKEN_A} hold this turn open"
_FLUSH_MSG_B = f"{_FLUSH_TOKEN_B} queued behind it"
_FLUSH_REPLY_A = "sentinel-flush-reply-3f7b"

_COMPOSER_PLACEHOLDER = "Send a message…"

_IMAGE = Path(__file__).resolve().parents[2] / "resources" / "test_image.png"

# Records, once per painted frame, the opacity of the action row under the reply
# that carries ``reply``. Sampled after layout, before paint.
_TRACK_REPLY_ACTIONS = """
(reply) => {
  window.__replyActionOpacity = [];
  const sample = () => {
    const bubble = [...document.querySelectorAll(
      '[data-testid="message-bubble"][data-role="assistant"]')].find(
      (b) => (b.textContent || '').includes(reply));
    const link = bubble && bubble.querySelector('[data-testid="copy-message-link"]');
    if (link) {
      window.__replyActionOpacity.push(
        Number(getComputedStyle(link.parentElement.parentElement).opacity));
    }
  };
  const frame = () => {
    const observer = new ResizeObserver(() => { observer.disconnect(); sample(); });
    observer.observe(document.documentElement);
    requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
}
"""


def _user_bubble(page: Page, text: str):
    """Locator for the user-message bubble carrying ``text``."""
    return page.locator('[data-testid="message-bubble"][data-role="user"]').filter(has_text=text)


def _send(page: Page, text: str) -> None:
    """Type ``text`` into the composer and click Send.

    Clicks the button by its accessible name ``Send`` — which is present
    only when the composer has a draft (while a turn streams with no
    draft the same button is the ``Interrupt`` square), so a successful
    click also confirms the draft registered.
    """
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible()
    composer.fill(text)
    page.get_by_role("button", name="Send", exact=True).click()


def test_optimistic_user_bubble_renders_then_persists_through_consume(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Send a message: it renders immediately and stays through the turn.

    Two claims, both about the optimistic-bubble lifecycle:

    1. The user bubble appears right after Send — before any assistant
       output — proving the optimistic render (``pendingUserMessages``)
       fires without waiting on the server.
    2. After the assistant's reply completes (so the message was
       consumed), there is still **exactly one** user bubble with that
       text. A count of 0 means the ``session.input.consumed`` promotion
       dropped the bubble; a count of 2 means it appended a committed
       block without clearing the optimistic one (double-render — the
       exact symptom this change targets).
    """
    base_url, session_id = seeded_session
    page.goto(f"{base_url}/c/{session_id}")

    _send(page, _PROMOTE_MSG)

    # (1) Optimistic render: visible well before the LLM replies.
    expect(_user_bubble(page, _PROMOTE_MSG)).to_be_visible(timeout=10_000)

    # Wait for the assistant turn to complete — a real assistant bubble
    # with non-whitespace text (not the "Working…" shimmer, which has a
    # different testid). This guarantees the consume + promote happened.
    assistant = page.locator('[data-testid="message-bubble"][data-role="assistant"]').first
    expect(assistant).to_have_text(re.compile(r"\S"), timeout=60_000)

    # (2) Exactly one user bubble survived the promote — not dropped, not
    # duplicated.
    expect(_user_bubble(page, _PROMOTE_MSG)).to_have_count(1)


def test_user_message_survives_navigation_away_and_back(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Send a message, navigate away and back: the bubble re-renders.

    Mirrors the reported symptom ("navigate away and back, the message
    doesn't render until history loads"). After the turn completes we
    leave the conversation (``/`` landing) and return to ``/c/<id>``,
    forcing a cold re-hydration from the snapshot. The user bubble must
    re-render from server state — if it only existed in client-only
    optimistic state it would be gone after the round trip.

    On this (non-native) agent the message is re-loaded from ``items``;
    the native ``pending_inputs`` replay that hydrates an *un-consumed*
    message is unit-tested (see module docstring). This still guards the
    ``bindStream`` hydration path against a regression that drops
    re-rendered user bubbles.
    """
    base_url, session_id = seeded_session
    page.goto(f"{base_url}/c/{session_id}")

    _send(page, _NAV_MSG)
    expect(_user_bubble(page, _NAV_MSG)).to_be_visible(timeout=10_000)

    # Let the turn finish so the message is committed server-side before
    # we navigate (the durable state we expect to re-hydrate).
    assistant = page.locator('[data-testid="message-bubble"][data-role="assistant"]').first
    expect(assistant).to_have_text(re.compile(r"\S"), timeout=60_000)

    # Navigate away to the landing route, then back into the chat.
    page.goto(f"{base_url}/")
    expect(page.get_by_placeholder(_COMPOSER_PLACEHOLDER)).to_have_count(0)
    page.goto(f"{base_url}/c/{session_id}")

    # Re-hydrated from the snapshot — exactly one bubble, no duplicate.
    expect(_user_bubble(page, _NAV_MSG)).to_have_count(1, timeout=30_000)
    expect(_user_bubble(page, _NAV_MSG)).to_be_visible()


def test_second_message_queued_while_first_streams_both_render(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Queue a second message while the first turn is active: both render.

    Sends A, then types B and clicks Send while A's turn is still in
    flight (the composer keeps a working Send button whenever it holds a
    draft — ``showInterruptButton = isWorking && !hasDraft``). Both user
    bubbles must render and, once everything settles, persist as exactly
    one bubble each.

    This exercises queueing two optimistic bubbles and promoting both as
    their ``session.input.consumed`` events arrive in order — a count
    other than 1 for either means the FIFO promotion dropped or
    duplicated a queued bubble.
    """
    base_url, session_id = seeded_session
    page.goto(f"{base_url}/c/{session_id}")

    _send(page, _QUEUE_MSG_A)
    # A's optimistic bubble is up; the turn is now (or about to be)
    # working. Queue B immediately by typing a draft and sending again.
    expect(_user_bubble(page, _QUEUE_MSG_A)).to_be_visible(timeout=10_000)
    _send(page, _QUEUE_MSG_B)
    expect(_user_bubble(page, _QUEUE_MSG_B)).to_be_visible(timeout=10_000)

    # Let both turns drain. Two distinct user messages were sent, so once
    # the session goes idle there must be exactly one bubble for each —
    # both consumed and promoted, neither dropped nor double-rendered.
    assistant = page.locator('[data-testid="message-bubble"][data-role="assistant"]').first
    expect(assistant).to_have_text(re.compile(r"\S"), timeout=60_000)
    expect(_user_bubble(page, _QUEUE_MSG_A)).to_have_count(1, timeout=60_000)
    expect(_user_bubble(page, _QUEUE_MSG_B)).to_have_count(1, timeout=60_000)


def test_reply_actions_stay_hidden_while_a_queued_follow_up_sends(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """A reply whose follow-up is already queued never shows its action row.

    The queue sends B as soon as A's turn ends. If the reply's actions became
    persistent in the frame between, they flashed in and faded out again.
    """
    base_url, session_id = seeded_session
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": _FLUSH_REPLY_A, "block": True}],
        key="queued-flush-a",
        match=_FLUSH_TOKEN_A,
    )
    configure_mock_llm(
        mock_llm_server_url, [{"text": "done"}], key="queued-flush-b", match=_FLUSH_TOKEN_B
    )
    # No title generation, so turn A is the only request that can take the gate.
    page.add_init_script("localStorage.setItem('omnigent:background-session-titles', 'off')")
    # Queue busy follow-ups instead of steering them (Always steer defaults on).
    page.add_init_script("localStorage.setItem('omnigent:always-steer', 'false')")
    page.goto(f"{base_url}/c/{session_id}")
    try:
        _send(page, _FLUSH_MSG_A)
        poll_until(
            lambda: httpx.get(f"{mock_llm_server_url}/gate/pending", timeout=5.0).json()["pending"]
        )
        _send(page, _FLUSH_MSG_B)
        expect(page.get_by_test_id("composer-queued-strip")).to_contain_text(_FLUSH_MSG_B)
        page.evaluate(_TRACK_REPLY_ACTIONS, _FLUSH_REPLY_A)
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0)

    expect(_user_bubble(page, _FLUSH_MSG_B)).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("working-indicator")).to_have_count(0, timeout=60_000)
    opacities = page.evaluate("() => window.__replyActionOpacity")
    assert opacities, "the reply to the first message never rendered"
    assert max(opacities) < 0.5, f"the reply's action row showed: {opacities}"


@pytest.mark.parametrize(
    ("queued_text", "edit_before_reload"),
    [(_RELOAD_MSG_B, False), (_RELOAD_MSG_B, True), ("", False)],
    ids=["queued", "edited", "image-only"],
)
def test_queued_message_returns_to_the_composer_after_a_reload(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
    queued_text: str,
    edit_before_reload: bool,
) -> None:
    """A queued message, with its image, is back in the composer after a reload."""
    base_url, session_id = seeded_session
    # Title generation sends the same text and can take a gate of its own.
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "done", "block": True}] * 4,
        key="queued-reload",
        match=_RELOAD_MSG_A,
    )
    # Queue busy follow-ups instead of steering them (Always steer defaults on).
    page.add_init_script("localStorage.setItem('omnigent:always-steer', 'false')")
    page.goto(f"{base_url}/c/{session_id}")
    try:
        _send(page, _RELOAD_MSG_A)
        poll_until(
            lambda: httpx.get(f"{mock_llm_server_url}/gate/pending", timeout=5.0).json()["pending"]
        )
        page.locator('input[type="file"][accept*="image/"]').set_input_files(str(_IMAGE))
        image_chip = page.get_by_role("button", name=f"Remove {_IMAGE.name}")
        expect(image_chip).to_be_visible(timeout=10_000)
        _send(page, queued_text)
        expect(page.get_by_test_id("composer-queued-strip")).to_contain_text(queued_text)
        expect(page.get_by_test_id("queued-message-attachments")).to_contain_text(_IMAGE.name)
        composer = page.get_by_label("Message the agent")
        if edit_before_reload:
            page.get_by_role("button", name="Edit queued message").click()
            expect(composer).to_have_value(queued_text)
            expect(image_chip).to_be_visible()

        page.reload()

        expect(image_chip).to_be_visible(timeout=30_000)
        expect(composer).to_have_value(queued_text)
    finally:
        for _ in range(4):
            httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0)
