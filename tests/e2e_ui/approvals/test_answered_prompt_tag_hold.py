"""E2E: an answered prompt's sidebar "Needs response" tag stays cleared until the count drops.

The browser must actually hear that drop, and one rescan tick cannot tell a count-driven hold
from the old fixed 6 s one, so the first test holds back the session-updates frames and releases
them once the tag's absence is confirmed past that window; the prompt, the answer and the
server's count are all real.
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
_RESOLVE_URL = re.compile(r"/v1/sessions/[^/]+/elicitations/[^/]+/resolve")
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
    pytest.fail(f"{why} ({time.monotonic() - started:.1f} s after the answer was accepted)")


def _assert_parked_prompt_finished(answered: threading.Thread, outcome: dict) -> None:
    """The parked hook POST finished on its own and the server allowed the gated call."""
    answered.join(timeout=30)
    assert not answered.is_alive(), "the parked prompt request never finished"
    assert "error" not in outcome, f"the parked prompt failed: {outcome.get('error')}"
    decision = outcome["response"]["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow", f"the parked prompt was not allowed: {decision}"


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
    # The settle window starts when the server accepts the answer, not at the click,
    # so a slow resolve POST cannot shorten the window below the old 6 s overlay.
    with page.expect_response(_RESOLVE_URL) as resolved:
        _pending_card(page).get_by_role("button", name="Approve", exact=True).click()
    assert resolved.value.ok, (
        f"the resolve call returned HTTP {resolved.value.status}, not a 2xx acceptance"
    )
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

    _assert_parked_prompt_finished(answered, outcome)


@pytest.mark.timeout(120)
def test_unsent_answer_brings_the_tag_back_at_once(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """A failed submit restores the tag immediately rather than after the overlay's cap."""
    base_url, session_id = seeded_session
    unsent: list[Route] = []
    page.route(_RESOLVE_URL, lambda route: unsent.append(route))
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
    page.unroute(_RESOLVE_URL)
    page.get_by_role("button", name="Retry").click()
    expect(tag).to_have_count(0)
    _assert_parked_prompt_finished(answered, outcome)


@pytest.mark.parametrize("round_number", range(6))
@pytest.mark.timeout(120)
def test_zz_prompt_raised_while_opening(
    page: Page, seeded_session: tuple[str, str], round_number: int
) -> None:
    """Probe: the live stream opens only after the prompt is raised."""
    base_url, session_id = seeded_session
    held: list[Route] = []
    released = []

    def hold(route: Route) -> None:
        if released:
            route.continue_()
        else:
            held.append(route)

    page.route(re.compile(r"/v1/sessions/[^/]+/stream"), hold)
    _open_session(page, base_url, session_id)
    expect(page.get_by_text("What should we work on?")).to_be_visible(timeout=15_000)
    answered, outcome = _park_prompt(base_url, session_id)
    expect(_awaiting_tag(page, session_id)).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)
    assert held, "no stream open was held"
    released.append(True)
    for route in held:
        route.continue_()
    opened = time.monotonic()
    expect(_pending_card(page)).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)
    print(f"CARD AFTER {time.monotonic() - opened:.1f} s")
    _pending_card(page).get_by_role("button", name="Approve", exact=True).click()
    _assert_parked_prompt_finished(answered, outcome)
