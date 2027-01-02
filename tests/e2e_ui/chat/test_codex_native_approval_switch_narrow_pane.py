"""E2E: switching a codex-native session's approval mode from a phone-width page.

The phone viewport is narrow enough to wrap both Codex permission echo spellings.
The switch Codex applied must still succeed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time

import pytest
from playwright.sync_api import Browser, ViewportSize, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.chat.test_chat_view_native_tmux_attach import _tmux_pane, _window_size
from tests.e2e_ui.chat.test_claude_native_permission_switch_from_dont_ask import _wait_for_footer
from tests.e2e_ui.chat.test_hidden_terminal_scrollbar import _select_view

_PHONE_VIEWPORT: ViewportSize = {"width": 320, "height": 844}
_TARGET_MODE = "approve-for-me"
_TARGET_LABEL = "Approve for me"
_CONFIRMATION_MARKERS = ("Permissions updated to", "Permission selection requested:")


def _pane_screen(socket: str, target: str) -> str:
    """Read the pane without attaching, which would resize it to the reader."""
    return subprocess.run(
        ["tmux", "-S", socket, "capture-pane", "-p", "-t", target],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout


@pytest.mark.nightly
@pytest.mark.timeout(420)
@pytest.mark.skipif(
    not shutil.which("codex") or not shutil.which("tmux"), reason="codex and tmux are required"
)
def test_codex_approval_switch_succeeds_in_phone_width_pane(
    browser: Browser,
    native_codex_mock_session: tuple[str, str],
) -> None:
    """Picking Approve for me at phone width applies without a confirmation timeout."""
    base_url, session_id = native_codex_mock_session
    _wait_for_footer(base_url, session_id, "codex", timeout_s=120.0)
    socket, target = _tmux_pane(base_url, session_id)
    wide = _window_size(socket, target)

    context = browser.new_context(viewport=_PHONE_VIEWPORT)
    try:
        page = context.new_page()
        page.goto(f"{base_url}/c/{session_id}")
        # Terminal view narrows Codex's pane to the phone; it stays narrow after Chat detaches.
        _select_view(page, "terminal")
        sizes: list[str] = []

        def narrowed() -> bool:
            # xterm fits in steps, so wait for a size that holds.
            sizes.append(_window_size(socket, target))
            return sizes[-1] != wide and sizes[-3:] == [sizes[-1]] * 3

        poll_until(narrowed, timeout_s=60.0, interval_s=0.5)
        _select_view(page, "chat")
        page.get_by_label("Message the agent").click()
        chip = page.get_by_test_id("composer-permission-chip")
        expect(chip).to_be_visible()
        chip.click()
        with page.expect_response(
            lambda r: r.request.method == "PATCH" and r.url.endswith(f"/v1/sessions/{session_id}"),
            timeout=60_000,
        ) as switched:
            page.get_by_test_id(f"composer-permission-option-{_TARGET_MODE}").click()
        response = switched.value
        assert json.loads(response.request.post_data or "{}") == {"approval_mode": _TARGET_MODE}
        assert response.status == 200, response.text()
        expect(chip).to_have_attribute("aria-label", f"Permission mode: {_TARGET_LABEL}")
        deadline = time.monotonic() + 30.0
        screen = ""
        while time.monotonic() < deadline:
            screen = _pane_screen(socket, target)
            rows = screen.splitlines()
            echo_rows = [
                index
                for index, row in enumerate(rows)
                if any(marker in row for marker in _CONFIRMATION_MARKERS)
            ]
            if echo_rows:
                echo_row = echo_rows[-1]
                break
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        else:
            pytest.fail(f"terminal never rendered a confirmation marker; last screen:\n{screen}")
        # Without the wrap this test no longer covers the narrow-pane confirmation.
        assert _TARGET_LABEL not in rows[echo_row], screen
        assert " ".join(row.strip() for row in rows[echo_row : echo_row + 2]).endswith(
            _TARGET_LABEL
        ), screen
    finally:
        context.close()
