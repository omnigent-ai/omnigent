"""Chat view must not attach a hidden client to a native session's tmux pane.

Under ``window-size=latest`` an attached control client resizes the shared
window, reflowing the user's own terminal that runs the same session.
"""

from __future__ import annotations

import contextlib
import subprocess
import time

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.chat.test_hidden_terminal_scrollbar import _select_view

_COMPOSER = "Message the agent"
_TERMINAL_READY_TIMEOUT_S = 120.0
_CHAT_VIEW_OBSERVE_S = 10.0


def _tmux_pane(base_url: str, session_id: str) -> tuple[str, str]:
    """Return the session terminal's ``(tmux_socket, tmux_target)`` once advertised."""
    found: list[tuple[str, str]] = []

    def advertised() -> bool:
        rows = httpx.get(f"{base_url}/v1/sessions/{session_id}/resources", timeout=10.0)
        for item in rows.json().get("data", []) if rows.status_code == 200 else []:
            meta = item.get("metadata") or {}
            if item.get("type") == "terminal" and meta.get("tmux_socket"):
                found.append((meta["tmux_socket"], meta["tmux_target"]))
                return True
        return False

    poll_until(advertised, timeout_s=_TERMINAL_READY_TIMEOUT_S, interval_s=1.0)
    return found[0]


def _control_clients(socket: str) -> list[str]:
    result = subprocess.run(
        ["tmux", "-S", socket, "list-clients", "-F", "#{client_control_mode} #{client_name}"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return [line[2:] for line in result.stdout.splitlines() if line.startswith("1 ")]


def _window_size(socket: str, target: str) -> str:
    result = subprocess.run(
        [
            "tmux",
            "-S",
            socket,
            "display-message",
            "-p",
            "-t",
            target,
            "#{window_width}x#{window_height}",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout.strip()


def _open_session_in_chat_view(page: Page, base_url: str, session_id: str) -> None:
    page.goto(base_url)
    page.locator(f'li[data-sidebar-session-id="{session_id}"]').click(timeout=60_000)
    expect(page.get_by_label(_COMPOSER).first).to_be_visible(timeout=60_000)
    expect(page.get_by_test_id("view-mode-chat")).to_have_attribute("aria-pressed", "true")


@pytest.mark.timeout(420)
def test_chat_view_leaves_native_tmux_pane_unattached(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
) -> None:
    base_url, session_id = native_claude_mock_session
    socket, target = _tmux_pane(base_url, session_id)
    size_before = _window_size(socket, target)
    page: Page = request.getfixturevalue("page")

    _open_session_in_chat_view(page, base_url, session_id)

    deadline = time.monotonic() + _CHAT_VIEW_OBSERVE_S
    while time.monotonic() < deadline:
        attached = _control_clients(socket)
        assert not attached, (
            f"Chat view attached tmux control client(s) {attached}; "
            f"window {size_before} -> {_window_size(socket, target)}"
        )
        time.sleep(0.25)
    assert _window_size(socket, target) == size_before


@pytest.mark.timeout(420)
def test_returning_to_chat_view_detaches_native_tmux_pane(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
) -> None:
    base_url, session_id = native_claude_mock_session
    socket, _target = _tmux_pane(base_url, session_id)
    page: Page = request.getfixturevalue("page")
    _open_session_in_chat_view(page, base_url, session_id)

    _select_view(page, "terminal")
    poll_until(lambda: _control_clients(socket), timeout_s=60.0)
    _select_view(page, "chat")
    expect(page.get_by_label(_COMPOSER).first).to_be_visible(timeout=30_000)

    with contextlib.suppress(AssertionError):
        poll_until(lambda: not _control_clients(socket), timeout_s=_CHAT_VIEW_OBSERVE_S)
    attached = _control_clients(socket)
    assert not attached, (
        f"tmux control client(s) {attached} still attached "
        f"{_CHAT_VIEW_OBSERVE_S:g}s after returning to Chat view"
    )
