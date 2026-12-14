"""Browser contract: a session's terminal stays attached while another session is open.

Two terminal-first sessions run real xterm terminals against mocked attach
WebSockets. Switching A -> B -> A must bring back A's same terminal, still
connected, without dialing A again, and A's terminal sits off screen while B
is open so xterm stops drawing it.
"""

from __future__ import annotations

import re
from collections import Counter
from contextlib import contextmanager

from playwright.sync_api import Page, WebSocketRoute, expect

from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    chat_session_handle,
    list_payload,
)

_TERMINAL_ID = "terminal_codex_main"
_ATTACH_PATH = re.compile(r"/sessions/([^/]+)/resources/terminals/")
# The terminal pane on screen; hidden warm sessions' panes have data-visible="false".
_SHOWN_TERMINAL = (
    '[data-testid="main-terminal-view"][data-visible="true"] [data-testid="terminal-view"]'
)


def _make_terminal_first(chat: ChatSessionContract, title: str) -> None:
    """Serve *chat* as a codex-native session whose agent terminal is running."""
    chat.harness = "codex-native"
    chat.update_session(
        title=title,
        labels={"omnigent.ui": "terminal", "omnigent.wrapper": "codex-native-ui"},
    )
    chat.contract.json(f"/v1/sessions/{chat.session_id}/codex_goal", {"goal": None})
    chat.contract.json(
        f"/v1/sessions/{chat.session_id}/resources/terminals",
        list_payload(
            [
                {
                    "id": _TERMINAL_ID,
                    "object": "session.resource",
                    "type": "terminal",
                    "session_id": chat.session_id,
                    "name": "codex:main",
                    "metadata": {"terminal_name": "codex", "session_key": "main", "running": True},
                }
            ]
        ),
    )


def test_switching_back_reveals_the_same_live_terminal(
    page: Page, chat_session_contract: ChatSessionContract
) -> None:
    chat = chat_session_contract
    contract = chat.contract
    attaches: Counter[str] = Counter()

    def attach(socket: WebSocketRoute) -> None:
        match = _ATTACH_PATH.search(socket.url)
        assert match is not None, socket.url
        attaches[match.group(1)] += 1
        socket.send(b"$ ")

    contract.websocket(f"**/resources/terminals/{_TERMINAL_ID}/attach*", attach)
    page.add_init_script("localStorage.setItem('omnigent:default-transcript-view', 'terminal')")
    page.set_viewport_size({"width": 1440, "height": 900})

    with contextmanager(chat_session_handle)(page, contract, session_id="other-session") as other:
        for handle, title in ((chat, "Terminal session A"), (other, "Terminal session B")):
            _make_terminal_first(handle, title)
        contract.json(
            "/v1/sessions",
            lambda _request: list_payload([chat.session_snapshot(), other.session_snapshot()]),
        )
        contract.json(
            "/health",
            {
                "sessions": {
                    handle.session_id: {"host_online": True, "runner_online": True}
                    for handle in (chat, other)
                }
            },
        )

        page.goto(chat.url)
        chat.wait_for_stream()
        shown = page.locator(_SHOWN_TERMINAL)
        expect(shown).to_have_attribute("data-state", "connected")
        shown.evaluate("element => { element.dataset.sessionMark = 'a'; }")
        assert attaches == {chat.session_id: 1}

        # B has not been opened yet, so this switch also waits on its snapshot.
        page.locator(f'li[data-sidebar-session-id="{other.session_id}"] a').first.click()
        expect(page).to_have_url(other.url)
        session_b_terminal = page.locator(f'{_SHOWN_TERMINAL}:not([data-session-mark="a"])')
        expect(session_b_terminal).to_have_attribute("data-state", "connected")
        session_a_terminal = page.locator('[data-session-mark="a"]')
        expect(session_a_terminal).to_have_count(1)
        expect(session_a_terminal).to_have_attribute("data-state", "connected")
        assert session_a_terminal.evaluate("element => element.getBoundingClientRect().right") <= 0
        assert attaches == {chat.session_id: 1, other.session_id: 1}

        page.locator(f'li[data-sidebar-session-id="{chat.session_id}"] a').first.click()
        expect(page).to_have_url(chat.url)
        expect(shown).to_have_attribute("data-session-mark", "a")
        expect(shown).to_have_attribute("data-state", "connected")
        assert shown.evaluate("element => element.getBoundingClientRect().left") >= 0
        expect(page.get_by_text("Connecting…")).to_have_count(0)
        assert attaches == {chat.session_id: 1, other.session_id: 1}
