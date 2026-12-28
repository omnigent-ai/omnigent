"""E2E: a session with an unseen reply stays out of the Inbox and its badge.

The sidebar's unread dot is where a finished session's new output shows. The
Inbox and its badge are kept for items that need the user: here an unread
reply leaves both empty, while a pending approval beside it is listed and
counted until it is answered.

The shared server may hold more sessions than one Inbox page, so the test seeds
a full page of older sessions itself and always checks the paged empty state.
"""

from __future__ import annotations

import contextlib
import re
import threading
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests._helpers.session import post_session_bundle
from tests.e2e_ui.approvals.test_inbox_approval import (
    _assert_allow,
    _park_in_thread,
    _pending_elicitations,
)
from tests.e2e_ui.conftest import (
    _build_hello_world_bundle,
    _recording_requested,
    configure_mock_llm,
)
from tests.e2e_ui.sessions._sidebar_helpers import sidebar_row, unread_dot

_REPLY = "Refactor finished: 3 files changed, all tests green."
_TURN_TIMEOUT_MS = 60_000
_ANY_BADGE = re.compile(r"inbox items? waiting")
# Lets a wrongly listed row render before the absence checks run.
_SETTLE_MS = 1_000
_RECORDING_HOLD_MS = 3_000
# One Inbox page holds 30 sessions; this many older ones always leave a next page.
_FULL_PAGE_SESSIONS = 30
_EMPTY_LOADED = "Nothing waiting in the loaded items"


@pytest.fixture
def paged_session_pair(
    request: pytest.FixtureRequest, live_server: str
) -> Iterator[tuple[str, str, str]]:
    """Seed a full Inbox page of older sessions, then the test's own pair.

    :param request: Pytest request, to create the pair after the older page.
    :param live_server: Spawned server fixture.
    :returns: ``seeded_session_pair``'s ``(base_url, unread_id, approval_id)``.
    """
    session_ids: list[str] = []
    try:
        for _ in range(_FULL_PAGE_SESSIONS):
            create = post_session_bundle(
                httpx.post, f"{live_server}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
            )
            create.raise_for_status()
            session_ids.append(create.json()["session_id"])
        _wait_for_next_second()
        yield request.getfixturevalue("seeded_session_pair")
    finally:
        for session_id in session_ids:
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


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


def _reply_arrived(base_url: str, session_id: str) -> bool:
    """True once the scripted reply is in the session's transcript."""
    resp = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items", params={"limit": 100}, timeout=15.0
    )
    resp.raise_for_status()
    return _REPLY in resp.text


def _hold_for_recording(page: Page, request: pytest.FixtureRequest) -> None:
    """Pause on the state on screen so a filmed run can be read; no-op otherwise."""
    if _recording_requested(request.node):
        page.wait_for_timeout(_RECORDING_HOLD_MS)


def test_inbox_lists_and_counts_only_what_needs_the_user(
    request: pytest.FixtureRequest,
    paged_session_pair: tuple[str, str, str],
    mock_llm_server_url: str,
) -> None:
    """An unread reply lights only the sidebar dot; a pending approval is listed and counted."""
    base_url, unread_id, approval_id = paged_session_pair
    marker = _queue_reply(mock_llm_server_url)

    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/inbox")
    expect(page.get_by_text(_EMPTY_LOADED)).to_be_visible(timeout=30_000)

    # A reply that lands off-screen lights the sidebar dot but not the Inbox.
    _wait_for_next_second()
    _send_user_message(base_url, unread_id, f"Summarize the refactor. Marker: {marker}")
    poll_until(lambda: _reply_arrived(base_url, unread_id), timeout_s=_TURN_TIMEOUT_MS / 1000)
    dot = unread_dot(sidebar_row(page, unread_id))
    expect(dot).to_be_visible(timeout=_TURN_TIMEOUT_MS)
    page.wait_for_timeout(_SETTLE_MS)
    expect(page.get_by_test_id("inbox-item")).to_have_count(0)
    expect(page.get_by_text(_EMPTY_LOADED)).to_be_visible()
    expect(page.get_by_label(_ANY_BADGE)).to_have_count(0)
    # There is no Unread tab to list the session under.
    expect(page.get_by_role("tab", name="Unread")).to_have_count(0)
    _hold_for_recording(page, request)

    # After a reload the session is still unread, and still not in the Inbox.
    page.reload()
    expect(page.get_by_text(_EMPTY_LOADED)).to_be_visible(timeout=30_000)
    expect(page.get_by_role("tab", name="Unread")).to_have_count(0)
    expect(dot).to_be_visible(timeout=30_000)
    expect(page.get_by_label(_ANY_BADGE)).to_have_count(0)
    _hold_for_recording(page, request)

    workers: list[threading.Thread] = []
    try:
        # Another session's approval is listed and counted beside the unread one.
        page.get_by_role("tab", name="All").click()
        sink = _park_in_thread(base_url, approval_id, f"elicit_claude_{uuid.uuid4().hex}", workers)
        card = page.locator('[data-testid="approval-card"][data-state="pending"]')
        expect(card).to_be_visible(timeout=30_000)
        expect(page.get_by_test_id("inbox-item")).to_have_count(1)
        expect(page.get_by_label("1 inbox item waiting")).to_be_visible()
        _hold_for_recording(page, request)

        # Answering it empties the Inbox and badge; the unread session keeps its dot.
        card.get_by_role("button", name="Approve", exact=True).click()
        _assert_allow(sink, "inbox approval")
        expect(page.get_by_test_id("inbox-item")).to_have_count(0, timeout=30_000)
        expect(page.get_by_label(_ANY_BADGE)).to_have_count(0, timeout=30_000)
        expect(page.get_by_text(_EMPTY_LOADED)).to_be_visible()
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
