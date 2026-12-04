"""An unsent draft follows a native Claude session across the Chat/Terminal switch.

A real Claude Code CLI runs against the mock model backend. The Terminal view's
input box is read over the read-only attach stream, as a viewer sees it.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.chat.test_native_claude_quota_error_in_chat import _terminal_screen_text
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _focus_tui,
    _open_terminal_view,
    _wait_terminal_connected,
)

_log = logging.getLogger(__name__)

_COMPOSER_LABEL = "Message the agent"
_PROMPT_GLYPH = "❯"
_TUI_READY_TIMEOUT_S = 90.0
_OBSERVATION_WINDOW_S = 10.0


def _wait_for_screen(
    base_url: str, session_id: str, shows: Callable[[str], bool], timeout_s: float
) -> str:
    """Return the terminal screen once *shows* accepts it, or the last screen at the deadline."""
    deadline = time.monotonic() + timeout_s
    screen = ""
    while time.monotonic() < deadline:
        screen = _terminal_screen_text(base_url, session_id)
        if shows(screen):
            return screen
    return screen


def _shows_empty_input_box(screen: str) -> bool:
    return any(line.strip() == _PROMPT_GLYPH for line in screen.splitlines())


def _open_session_in_chat_view(page: Page, base_url: str, session_id: str) -> None:
    page.goto(f"{base_url}/c/{session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    screen = _wait_for_screen(base_url, session_id, _shows_empty_input_box, _TUI_READY_TIMEOUT_S)
    assert _shows_empty_input_box(screen), f"Claude Code input box never appeared:\n{screen}"
    _ensure_chat_view(page)
    expect(page.get_by_label(_COMPOSER_LABEL)).to_have_value("", timeout=30_000)


def _type_chat_draft(page: Page, draft: str) -> None:
    composer = page.get_by_label(_COMPOSER_LABEL)
    composer.click()
    page.keyboard.type(draft, delay=40)
    expect(composer).to_have_value(draft)
    page.wait_for_timeout(1_500)


@pytest.mark.timeout(300)
def test_chat_draft_shows_in_terminal_input(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
) -> None:
    base_url, session_id = native_claude_mock_session
    page: Page = request.getfixturevalue("page")
    draft = f"chat draft {uuid.uuid4().hex[:8]} keep typing"
    _open_session_in_chat_view(page, base_url, session_id)

    _type_chat_draft(page, draft)
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    screen = _wait_for_screen(
        base_url, session_id, lambda text: draft in text, _OBSERVATION_WINDOW_S
    )
    _log.info("session %s terminal screen after switch:\n%s", session_id, screen)

    assert draft in screen, (
        f"the chat draft {draft!r} is missing from the Terminal view's input box:\n{screen}"
    )


@pytest.mark.timeout(300)
def test_terminal_draft_shows_in_chat_composer(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
) -> None:
    base_url, session_id = native_claude_mock_session
    page: Page = request.getfixturevalue("page")
    draft = f"terminal draft {uuid.uuid4().hex[:8]} keep typing"
    _open_session_in_chat_view(page, base_url, session_id)

    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _focus_tui(page)
    page.keyboard.type(draft, delay=40)
    screen = _wait_for_screen(base_url, session_id, lambda text: draft in text, 20.0)
    assert draft in screen, f"the typed draft never reached Claude Code's input box:\n{screen}"
    _log.info("session %s terminal screen before switch:\n%s", session_id, screen)
    page.wait_for_timeout(1_500)

    _ensure_chat_view(page)
    composer = page.get_by_label(_COMPOSER_LABEL)
    expect(composer).to_be_visible(timeout=30_000)
    composer_text = composer.input_value()
    deadline = time.monotonic() + _OBSERVATION_WINDOW_S
    while draft not in composer_text and time.monotonic() < deadline:
        page.wait_for_timeout(500)
        composer_text = composer.input_value()
    _log.info("session %s chat composer after switch: %r", session_id, composer_text)

    assert draft in composer_text, (
        f"the terminal draft {draft!r} is missing from the chat composer: {composer_text!r}"
    )


@pytest.mark.timeout(300)
def test_chat_draft_survives_terminal_round_trip(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
) -> None:
    base_url, session_id = native_claude_mock_session
    page: Page = request.getfixturevalue("page")
    draft = f"round trip draft {uuid.uuid4().hex[:8]}"
    _open_session_in_chat_view(page, base_url, session_id)

    _type_chat_draft(page, draft)
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    page.wait_for_timeout(2_000)
    _ensure_chat_view(page)

    composer = page.get_by_label(_COMPOSER_LABEL)
    expect(composer).to_have_value(draft, timeout=5_000)
    page.wait_for_timeout(5_000)
    expect(composer).to_have_value(draft)
    _log.info("session %s chat composer after round trip: %r", session_id, composer.input_value())
