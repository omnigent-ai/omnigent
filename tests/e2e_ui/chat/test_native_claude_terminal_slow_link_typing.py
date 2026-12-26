"""Typing into Claude Code's Terminal view shows each key at once over a slow link.

A real Claude Code CLI runs against the mock model backend. The page delays its
terminal attach socket both ways, as a distant host's round trip does, and the
test times how long a keystroke takes to change what the screen shows at the
input caret.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable

import pytest
from playwright.sync_api import Page

from tests.e2e_ui.chat.test_composer_draft_view_switch import (
    _shows_empty_input_box,
    _wait_for_screen,
)
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _TERMINAL_VIEW,
    _focus_tui,
    _open_terminal_view,
    _wait_terminal_connected,
)

_log = logging.getLogger(__name__)

_ATTACH_DELAY_MS = 450
_KEYSTROKE_BUDGET_S = 0.3
_TUI_READY_TIMEOUT_S = 90.0

# Delays only terminal attach sockets, both ways, keeping frame order.
_DELAY_ATTACH_SOCKETS = """
(() => {
  const DELAY = ATTACH_DELAY_MS;
  const isAttach = (ws) => String(ws.url).includes('/attach');
  const send = WebSocket.prototype.send;
  WebSocket.prototype.send = function (data) {
    if (!isAttach(this)) return send.call(this, data);
    setTimeout(() => { try { send.call(this, data); } catch {} }, DELAY);
  };
  const addEventListener = WebSocket.prototype.addEventListener;
  WebSocket.prototype.addEventListener = function (type, listener, options) {
    if (type !== 'message' || !isAttach(this) || typeof listener !== 'function') {
      return addEventListener.call(this, type, listener, options);
    }
    const delayed = function (event) { setTimeout(() => listener.call(this, event), DELAY); };
    return addEventListener.call(this, type, delayed, options);
  };
})();
""".replace("ATTACH_DELAY_MS", str(_ATTACH_DELAY_MS))


def _shows_typed(text: str) -> Callable[[str], bool]:
    typed = re.compile(rf"❯\s+{re.escape(text)}\s*$", re.MULTILINE)
    return lambda screen: typed.search(screen) is not None


def _caret_clip(page: Page) -> dict[str, float]:
    """The page area of the input caret's cell and the two cells after it."""
    return page.locator(_TERMINAL_VIEW).last.evaluate(
        """(view) => {
          const screen = view.querySelector('.xterm-screen').getBoundingClientRect();
          const caret = view.querySelector('.xterm-helper-textarea').style;
          const width = parseFloat(caret.width);
          return {
            x: screen.left + parseFloat(caret.left),
            y: screen.top + parseFloat(caret.top),
            width: 3 * width,
            height: parseFloat(caret.height),
          };
        }"""
    )


def _seconds_until_caret_shows(page: Page, key: str) -> tuple[float, str]:
    """Type *key*; return how long the caret's cells take to change and the drawn prediction."""
    clip = _caret_clip(page)
    idle: set[bytes] = set()
    sampled_until = time.monotonic() + 1.5
    while time.monotonic() < sampled_until:
        idle.add(page.screenshot(clip=clip))
    pressed = time.monotonic()
    page.keyboard.type(key)
    while time.monotonic() - pressed < 5:
        if page.screenshot(clip=clip) not in idle:
            elapsed = time.monotonic() - pressed
            predicted = page.locator(_TERMINAL_VIEW).last.evaluate(
                "(view) => view.querySelector('.terminal-local-echo')?.textContent ?? ''"
            )
            return elapsed, predicted
    raise AssertionError(f"{key!r} never showed at the input caret within 5 s")


@pytest.mark.timeout(300)
def test_typed_keys_show_before_a_slow_link_echoes_them(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
) -> None:
    base_url, session_id = native_claude_mock_session
    page: Page = request.getfixturevalue("page")
    page.add_init_script(_DELAY_ATTACH_SOCKETS)
    page.goto(f"{base_url}/c/{session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    screen = _wait_for_screen(base_url, session_id, _shows_empty_input_box, _TUI_READY_TIMEOUT_S)
    assert _shows_empty_input_box(screen), f"Claude Code input box never appeared:\n{screen}"
    _focus_tui(page)

    page.keyboard.type("h")
    screen = _wait_for_screen(base_url, session_id, _shows_typed("h"), 20.0)
    assert _shows_typed("h")(screen), f"the first key never reached the input box:\n{screen}"
    page.wait_for_timeout(4 * _ATTACH_DELAY_MS)

    elapsed, predicted = _seconds_until_caret_shows(page, "i")
    _log.info("the key showed at the caret after %.0f ms", elapsed * 1000)
    page.keyboard.type(" there", delay=120)
    screen = _wait_for_screen(base_url, session_id, _shows_typed("hi there"), 20.0)
    assert _shows_typed("hi there")(screen), f"the typed text never reached the box:\n{screen}"
    # Lets the delayed echo reach the page, so a recording ends on the typed text.
    page.wait_for_timeout(4 * _ATTACH_DELAY_MS)
    assert elapsed < _KEYSTROKE_BUDGET_S, (
        f"a typed key took {elapsed * 1000:.0f} ms to show at the caret over a "
        f"{2 * _ATTACH_DELAY_MS} ms round trip (budget {_KEYSTROKE_BUDGET_S * 1000:.0f} ms)"
    )
    assert predicted == "i", f"the caret changed but drew {predicted!r}, not the typed key"
