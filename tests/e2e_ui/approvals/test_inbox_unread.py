"""E2E: a session with an unseen reply stays out of the Inbox and its badge.

The sidebar's unread dot is where a finished session's new output shows. The
Inbox and its badge are kept for items that need the user: here an unread
reply leaves both empty, while a pending approval beside it is listed and
counted until it is answered.
"""

from __future__ import annotations

import contextlib
import re
import threading
import time
import uuid

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.approvals.test_inbox_approval import (
    _assert_allow,
    _park_in_thread,
    _pending_elicitations,
)
from tests.e2e_ui.conftest import _recording_requested, configure_mock_llm
from tests.e2e_ui.sessions._sidebar_helpers import (
    mark_other_sessions_read,
    sidebar_row,
    unread_dot,
)

_REPLY = "Refactor finished: 3 files changed, all tests green."
_TURN_TIMEOUT_MS = 60_000
_ANY_BADGE = re.compile(r"inbox items? waiting")
# Lets a wrongly listed row render before the absence checks run.
_SETTLE_MS = 1_000
_RECORDING_HOLD_MS = 3_000


def _send_user_message(base_url: str, session_id: str, text: str) -> None:
    """Start a turn through the events API, as another client would.

    :param base_url: Live server base URL.
    :param session_id: Session to message.
    :param text: User message text.
    """
    httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
        },
        timeout=30.0,
    ).raise_for_status()


def _wait_for_next_second() -> None:
    """Let ``updated_at`` (whole seconds) move past the read-as-of-load baseline."""
    time.sleep(1.1)


def _queue_reply(mock_llm_server_url: str) -> str:
    """Script the agent's reply and return the marker that triggers it."""
    marker = f"inbox-unread-{uuid.uuid4().hex[:8]}"
    # Several copies so a title-generation call matching the prompt can't drain the queue.
    configure_mock_llm(mock_llm_server_url, [{"text": _REPLY}] * 3, match=marker)
    return marker


def _hold_for_recording(page: Page, request: pytest.FixtureRequest) -> None:
    """Pause on the state on screen so a filmed run can be read; no-op otherwise."""
    if _recording_requested(request.node):
        page.wait_for_timeout(_RECORDING_HOLD_MS)


def _reply_lands_unread(page: Page, base_url: str, session_id: str, marker: str) -> Locator:
    """Send a message from another client and wait for the sidebar's unread dot."""
    _wait_for_next_second()
    _send_user_message(base_url, session_id, f"Summarize the refactor. Marker: {marker}")
    dot = unread_dot(sidebar_row(page, session_id))
    expect(dot).to_be_visible(timeout=_TURN_TIMEOUT_MS)
    page.wait_for_timeout(_SETTLE_MS)
    return dot


def test_unread_reply_stays_out_of_inbox_and_badge(
    pytestconfig: pytest.Config,
    request: pytest.FixtureRequest,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """A reply that lands off-screen lights the sidebar dot but not the Inbox."""
    base_url, session_id = seeded_session
    marker = _queue_reply(mock_llm_server_url)
    # Each worker's tests share a server; only this session may count as unread.
    mark_other_sessions_read(pytestconfig, base_url, keep_id=session_id)

    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/inbox")
    expect(page.get_by_text("Nothing waiting on you")).to_be_visible(timeout=30_000)

    dot = _reply_lands_unread(page, base_url, session_id, marker)
    _hold_for_recording(page, request)
    expect(page.get_by_test_id("inbox-unread")).to_have_count(0)
    expect(page.get_by_test_id("inbox-item")).to_have_count(0)
    expect(page.get_by_text("Nothing waiting on you")).to_be_visible()
    expect(page.get_by_label(_ANY_BADGE)).to_have_count(0)

    page.get_by_role("tab", name="Unread").click()
    expect(page.get_by_text("You’re all caught up")).to_be_visible()
    expect(page.get_by_test_id("inbox-unread")).to_have_count(0)
    _hold_for_recording(page, request)

    # After a reload the session is still unread, and still not in the Inbox.
    page.reload()
    expect(page.get_by_role("tab", name="Unread")).to_have_attribute(
        "aria-selected", "true", timeout=30_000
    )
    expect(page.get_by_text("You’re all caught up")).to_be_visible(timeout=30_000)
    expect(dot).to_be_visible(timeout=30_000)
    expect(page.get_by_label(_ANY_BADGE)).to_have_count(0)
    _hold_for_recording(page, request)


def test_pending_approval_counts_beside_an_unread_session(
    pytestconfig: pytest.Config,
    request: pytest.FixtureRequest,
    seeded_session_pair: tuple[str, str, str],
    mock_llm_server_url: str,
) -> None:
    """Only the approval is listed and counted; answering it empties the Inbox and badge."""
    base_url, unread_id, approval_id = seeded_session_pair
    marker = _queue_reply(mock_llm_server_url)
    mark_other_sessions_read(pytestconfig, base_url, keep_id=unread_id)

    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/inbox")
    expect(page.get_by_text("Nothing waiting on you")).to_be_visible(timeout=30_000)
    dot = _reply_lands_unread(page, base_url, unread_id, marker)
    expect(page.get_by_label(_ANY_BADGE)).to_have_count(0)
    _hold_for_recording(page, request)

    workers: list[threading.Thread] = []
    try:
        sink = _park_in_thread(base_url, approval_id, f"elicit_claude_{uuid.uuid4().hex}", workers)
        card = page.locator('[data-testid="approval-card"][data-state="pending"]')
        expect(card).to_be_visible(timeout=30_000)
        expect(page.get_by_test_id("inbox-item")).to_have_count(1)
        expect(page.get_by_test_id("inbox-unread")).to_have_count(0)
        expect(page.get_by_label("1 inbox item waiting")).to_be_visible()
        page.get_by_role("tab", name="Awaiting response").click()
        expect(card).to_be_visible()
        _hold_for_recording(page, request)

        card.get_by_role("button", name="Approve", exact=True).click()
        _assert_allow(sink, "inbox approval")
        expect(page.get_by_test_id("inbox-item")).to_have_count(0, timeout=30_000)
        expect(page.get_by_label(_ANY_BADGE)).to_have_count(0, timeout=30_000)
        expect(page.get_by_text("No approvals waiting")).to_be_visible()
        expect(dot).to_be_visible()
        _hold_for_recording(page, request)
    finally:
        # Cleanup must not mask the test's own failure, e.g. when the server is gone.
        pending_list: list[dict] = []
        with contextlib.suppress(Exception):
            pending_list = _pending_elicitations(base_url, approval_id)
        for pending in pending_list:
            elicitation_id = pending.get("elicitation_id")
            if not elicitation_id:
                continue
            with contextlib.suppress(Exception):
                httpx.post(
                    f"{base_url}/v1/sessions/{approval_id}/elicitations/{elicitation_id}/resolve",
                    json={"action": "decline"},
                    timeout=10.0,
                )
        for worker in workers:
            worker.join(timeout=5)
