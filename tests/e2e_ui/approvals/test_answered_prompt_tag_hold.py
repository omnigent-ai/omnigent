"""E2E: an answered prompt's sidebar "Needs response" tag stays cleared until the count drops.

Answering a prompt subtracts it from the session's pending count in the sidebar
at once, because the server's own count takes a moment to catch up. That
overlay used to end a fixed 6 s after the server accepted the answer. A count
reaching the browser later than that, as a slow session-updates rescan (4 s by
default) or a busy server can cause, brought the tag back on a prompt the user
had already answered. The overlay now lasts until the count drops, the answer
fails to send, or a 30 s cap passes.

The real server reports the drop within one rescan tick, which cannot tell the
two behaviours apart. The first test therefore holds back the session-updates
frames until it releases them, so the browser learns the count as late as a slow
tick would tell it. The prompt, the answer and the server's count are all real.
"""

from __future__ import annotations

import json
import re
import threading
import time

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, WebSocketRoute, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

_APPROVAL_CARD = '[data-testid="approval-card"]'
_UPDATES_SOCKET = re.compile(r"/v1/sessions/updates")
_PROMPT_TIMEOUT_MS = 15_000

# The overlay used to end 6 s after the server accepted the answer; wait past that.
_PAST_OLD_SETTLE_MS = 8_000


def _park_prompt(base_url: str, session_id: str) -> tuple[threading.Thread, dict]:
    """Park a gated Bash call on the server; the thread returns once it is answered."""
    outcome: dict = {}

    def post() -> None:
        try:
            response = httpx.post(
                f"{base_url}/v1/sessions/{session_id}/hooks/permission-request",
                json={"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/prod-data"}},
                timeout=120.0,
            )
            response.raise_for_status()
            outcome["response"] = response.json()
        except Exception as exc:  # reported by the caller once the UI assertions are done
            outcome["error"] = exc

    thread = threading.Thread(target=post, daemon=True)
    thread.start()
    return thread, outcome


def _awaiting_tag(page: Page, session_id: str) -> Locator:
    """The sidebar row's "Needs response" tag for *session_id*."""
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))
    return row.locator('[data-testid="session-state-badge"][data-state="awaiting"]')


def _pending_card(page: Page) -> Locator:
    return page.locator(f'{_APPROVAL_CARD}[data-state="pending"]').first


def _open_session(page: Page, base_url: str, session_id: str) -> None:
    """Open the chat with the workspace rail collapsed, so only the sidebar and card show."""
    page.add_init_script(
        "window.localStorage.setItem('omnigent:default-workspace-panel', 'collapsed')"
    )
    page.goto(f"{base_url}/c/{session_id}")


class _HeldUpdates:
    """Queue the session-updates frames sent to the browser until released."""

    def __init__(self, page: Page) -> None:
        self._holding = False
        self._queued: list[tuple[WebSocketRoute, str | bytes]] = []
        page.route_web_socket(_UPDATES_SOCKET, self._relay)

    def hold(self) -> None:
        self._holding = True

    def release(self) -> None:
        """Deliver the queued frames in order, then pass later ones straight through."""
        self._holding = False
        queued, self._queued = self._queued, []
        for socket, frame in queued:
            socket.send(frame)

    def held_count_for(self, session_id: str) -> int | None:
        """The pending count in the newest queued frame naming *session_id*, if any."""
        count = None
        for _socket, frame in self._queued:
            frames = json.loads(frame) if isinstance(frame, str) else {}
            for item in frames.get("items", []):
                if item.get("id") == session_id:
                    count = item.get("pending_elicitations_count")
        return count

    def _relay(self, socket: WebSocketRoute) -> None:
        # Frames from the page reach the server untouched; only the replies are held.
        server = socket.connect_to_server()

        def forward(frame: str | bytes) -> None:
            if self._holding:
                self._queued.append((socket, frame))
            else:
                socket.send(frame)

        server.on_message(forward)


def _assert_stays_hidden(tag: Locator, window_ms: int, why: str) -> None:
    """Fail if *tag* becomes visible at any point in the next *window_ms*."""
    started = time.monotonic()
    try:
        tag.wait_for(state="visible", timeout=window_ms)
    except PlaywrightTimeoutError:
        return
    pytest.fail(f"{why} ({time.monotonic() - started:.1f} s after the answer)")


@pytest.mark.timeout(120)
def test_answered_prompt_tag_stays_cleared_while_the_count_is_late(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """The tag stays gone past the old 6 s settle window, when the count is late."""
    base_url, session_id = seeded_session
    updates = _HeldUpdates(page)
    _open_session(page, base_url, session_id)

    answered, outcome = _park_prompt(base_url, session_id)
    expect(_pending_card(page)).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)
    tag = _awaiting_tag(page, session_id)
    expect(tag).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)

    updates.hold()
    _pending_card(page).get_by_role("button", name="Approve", exact=True).click()
    expect(tag).to_have_count(0)

    _assert_stays_hidden(
        tag,
        _PAST_OLD_SETTLE_MS,
        "the 'Needs response' tag came back for an answered prompt before the server's "
        "pending count dropped",
    )
    # The server did report the drop in that window; the browser had not heard it.
    assert updates.held_count_for(session_id) == 0, (
        "no held update carried the dropped count, so the late count was not exercised"
    )

    updates.release()
    expect(tag).to_have_count(0)

    answered.join(timeout=30)
    assert "error" not in outcome, f"the parked prompt failed: {outcome.get('error')}"


@pytest.mark.timeout(120)
def test_unsent_answer_brings_the_tag_back_at_once(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """A failed submit restores the tag immediately rather than after the overlay's cap."""
    base_url, session_id = seeded_session
    unsent: list[Route] = []
    resolve_url = re.compile(r"/v1/sessions/[^/]+/elicitations/[^/]+/resolve")
    page.route(resolve_url, lambda route: unsent.append(route))
    _open_session(page, base_url, session_id)

    answered, outcome = _park_prompt(base_url, session_id)
    expect(_pending_card(page)).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)
    tag = _awaiting_tag(page, session_id)
    expect(tag).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)

    _pending_card(page).get_by_role("button", name="Approve", exact=True).click()
    expect(tag).to_have_count(0)
    assert len(unsent) == 1, "the answer should have been sent exactly once"

    unsent[0].fulfill(status=500, content_type="application/json", body='{"error": "boom"}')

    # Far inside the 15 s submit timeout, so only releasing on the failure explains it.
    expect(tag).to_be_visible(timeout=3_000)
    expect(page.get_by_text("Not sent. Couldn't send.")).to_be_visible()

    # Answer for real so the parked call finishes before the session is torn down.
    page.unroute(resolve_url)
    page.get_by_role("button", name="Retry").click()
    expect(tag).to_have_count(0)
    answered.join(timeout=30)
    assert "error" not in outcome, f"the parked prompt failed: {outcome.get('error')}"
